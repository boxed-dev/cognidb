"""Access control and permissions management."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any

from ..core.exceptions import SecurityError


class Permission(Enum):
    """Database permissions."""
    SELECT = auto()
    INSERT = auto()
    UPDATE = auto()
    DELETE = auto()
    CREATE = auto()
    DROP = auto()
    ALTER = auto()
    EXECUTE = auto()


def _match(name: str, entries: Iterable[str]) -> str | None:
    """Find the permission entry covering ``name``, reading entries like SQL names.

    ``name`` is the resolved identifier (lowercase unless it is case-sensitive in
    the engine). An entry matches exactly, or the way an unquoted SQL identifier
    would: ``Customers`` covers ``customers``. It never works the other way, so
    ``users`` does not cover a separate, quoted ``"Users"`` table.
    """
    found = None
    for entry in entries:
        if entry == name:
            return entry
        if entry.lower() == name:
            found = entry
    return found


@dataclass
class TablePermissions:
    """Permissions for a specific table."""
    table_name: str
    allowed_operations: set[Permission] = field(
        default_factory=lambda: {Permission.SELECT}
    )
    allowed_columns: set[str] | None = None  # None means all columns
    row_filter: str | None = None  # SQL condition for row-level security
    
    def can_access_column(self, column: str) -> bool:
        """Check if column access is allowed."""
        if self.allowed_columns is None:
            return True
        return _match(column, self.allowed_columns) is not None
    
    def can_perform_operation(self, operation: Permission) -> bool:
        """Check if operation is allowed."""
        return operation in self.allowed_operations


@dataclass
class UserPermissions:
    """User's database permissions."""
    user_id: str
    is_admin: bool = False
    table_permissions: dict[str, TablePermissions] = field(default_factory=dict)
    global_permissions: set[Permission] = field(default_factory=set)
    max_rows_per_query: int = 10000
    max_execution_time: int = 30  # seconds
    allowed_schemas: set[str] = field(default_factory=set)
    
    def add_table_permission(self, table_perm: TablePermissions):
        """Add permissions for a table."""
        self.table_permissions[table_perm.table_name] = table_perm

    def permissions_for(self, table: str) -> TablePermissions | None:
        """The table's permission entry, if any (see ``_match`` for naming rules)."""
        entry = _match(table, self.table_permissions)
        return None if entry is None else self.table_permissions[entry]
    
    def can_access_table(self, table: str) -> bool:
        """Check if user can access table."""
        if self.is_admin:
            return True
        return self.permissions_for(table) is not None
    
    def can_perform_operation_on_table(self, table: str, operation: Permission) -> bool:
        """Check if user can perform operation on table."""
        if self.is_admin:
            return True
        table_perm = self.permissions_for(table)
        return table_perm is not None and table_perm.can_perform_operation(operation)


class AccessController:
    """
    Controls access to database resources.
    
    Enforced by the pipeline: table, column and operation permissions, and the
    per-query row limit. Not enforced: ``row_filter`` (a query touching such a
    table is refused; use database row-level security) and ``max_execution_time``
    (set the driver's ``query_timeout``).
    """
    
    def __init__(self):
        """Initialize access controller."""
        self.users: dict[str, UserPermissions] = {}
        self.default_permissions = UserPermissions(
            user_id="default",
            global_permissions={Permission.SELECT},
            max_rows_per_query=1000,
            max_execution_time=10
        )
    
    def add_user(self, user_permissions: UserPermissions):
        """Add user with permissions."""
        self.users[user_permissions.user_id] = user_permissions
    
    def get_user_permissions(self, user_id: str) -> UserPermissions:
        """Get user permissions or default if not found."""
        return self.users.get(user_id, self.default_permissions)
    
    def check_table_access(self, user_id: str, tables: list[str]) -> None:
        """
        Check if user can access all tables.
        
        Raises:
            SecurityError: If access denied
        """
        permissions = self.get_user_permissions(user_id)
        
        for table in tables:
            if not permissions.can_access_table(table):
                raise SecurityError(f"Access denied to table: {table}")
    
    def check_column_access(self, user_id: str, table: str, columns: list[str]) -> None:
        """
        Check if user can access columns.

        Fail closed: SELECT * (column ``*``) is denied when a column allowlist
        is set for the table (ADR 0005).

        Raises:
            SecurityError: If access denied
        """
        permissions = self.get_user_permissions(user_id)

        if not permissions.can_access_table(table):
            raise SecurityError(f"Access denied to table: {table}")

        if permissions.is_admin:
            return

        table_perm = permissions.permissions_for(table)
        if table_perm is not None:
            for column in columns:
                if column == "*" and table_perm.allowed_columns is not None:
                    raise SecurityError(
                        f"Access denied: SELECT * not allowed when column "
                        f"allowlist is set for table: {table}"
                    )
                if not table_perm.can_access_column(column):
                    raise SecurityError(f"Access denied to column: {table}.{column}")
    
    def check_operation(self, user_id: str, operation: Permission, tables: list[str]) -> None:
        """
        Check if user can perform operation.
        
        Raises:
            SecurityError: If operation not allowed
        """
        permissions = self.get_user_permissions(user_id)
        
        # Check global permissions first
        if operation in permissions.global_permissions:
            return
        
        # Check table-specific permissions
        for table in tables:
            if not permissions.can_perform_operation_on_table(table, operation):
                raise SecurityError(
                    f"Operation {operation.name} not allowed on table: {table}"
                )
    
    def get_row_filters(self, user_id: str, table: str) -> str | None:
        """Get row-level security filters for table."""
        permissions = self.get_user_permissions(user_id)
        
        if permissions.is_admin:
            return None
        
        table_perm = permissions.permissions_for(table)
        return table_perm.row_filter if table_perm else None

    def visible_schema(self, user_id: str, schema: Mapping[str, Any]) -> dict[str, Any]:
        """The part of ``schema`` this user may read.

        Used as the model's context, so it neither learns about hidden tables nor
        wastes its answer on a query that would be denied.
        """
        permissions = self.get_user_permissions(user_id)
        if permissions.is_admin:
            return dict(schema)
        visible: dict[str, Any] = {}
        for table, columns in schema.items():
            table_perm = permissions.permissions_for(table) or permissions.permissions_for(
                table.lower()
            )
            if table_perm is None:
                continue
            nested = columns.get("columns")
            source = nested if isinstance(nested, Mapping) else columns
            kept = {
                name: value
                for name, value in source.items()
                if table_perm.can_access_column(name)
                or table_perm.can_access_column(name.lower())
            }
            visible[table] = {**columns, "columns": kept} if source is nested else kept
        return visible
    
    def get_resource_limits(self, user_id: str) -> dict[str, int]:
        """Get resource limits for user."""
        permissions = self.get_user_permissions(user_id)
        
        return {
            'max_rows': permissions.max_rows_per_query,
            'max_execution_time': permissions.max_execution_time
        }
    
    def create_read_only_user(self, user_id: str, allowed_tables: list[str]) -> UserPermissions:
        """Create a read-only user with access to specific tables."""
        user = UserPermissions(
            user_id=user_id,
            global_permissions={Permission.SELECT},
            max_rows_per_query=5000,
            max_execution_time=20
        )
        
        for table in allowed_tables:
            user.add_table_permission(
                TablePermissions(
                    table_name=table,
                    allowed_operations={Permission.SELECT}
                )
            )
        
        self.add_user(user)
        return user
    
    def create_restricted_user(self, 
                             user_id: str,
                             table_permissions_dict: dict[str, dict[str, Any]]) -> UserPermissions:
        """
        Create user with specific table permissions.
        
        Args:
            user_id: User identifier
            table_permissions_dict: Dictionary of table permissions
                {
                    'users': {
                        'operations': ['SELECT'],
                        'columns': ['id', 'name', 'email'],
                        'row_filter': "department = 'sales'"
                    }
                }
        """
        user = UserPermissions(user_id=user_id)
        
        for table, perms in table_permissions_dict.items():
            operations = {
                Permission[op.upper()] for op in perms.get('operations', ['SELECT'])
            }
            
            table_perm = TablePermissions(
                table_name=table,
                allowed_operations=operations,
                allowed_columns=set(perms['columns']) if 'columns' in perms else None,
                row_filter=perms.get('row_filter')
            )
            
            user.add_table_permission(table_perm)
        
        self.add_user(user)
        return user