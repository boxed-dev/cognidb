"""Advanced prompt builder for SQL generation."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

from ..intent.resolver import table_columns


class PromptBuilder:
    """
    Builds optimized prompts for SQL generation.
    
    Features:
    - Schema-aware prompts
    - Few-shot examples
    - Database-specific hints
    - Query optimization suggestions
    """
    
    # Database-specific SQL dialects
    SQL_DIALECTS = {
        'mysql': {
            'limit': 'LIMIT {limit}',
            'string_concat': "CONCAT({args})",
            'current_date': 'CURDATE()',
            'date_format': "DATE_FORMAT({date}, '{format}')"
        },
        'postgresql': {
            'limit': 'LIMIT {limit}',
            'string_concat': "{args}",  # Uses ||
            'current_date': 'CURRENT_DATE',
            'date_format': "TO_CHAR({date}, '{format}')"
        },
        'sqlite': {
            'limit': 'LIMIT {limit}',
            'string_concat': "{args}",  # Uses ||
            'current_date': "DATE('now')",
            'date_format': "STRFTIME('{format}', {date})"
        }
    }
    
    def __init__(self, database_type: str = 'postgresql'):
        """
        Initialize prompt builder.
        
        Args:
            database_type: Type of database (mysql, postgresql, sqlite)
        """
        self.database_type = database_type
        self.dialect = self.SQL_DIALECTS.get(database_type, self.SQL_DIALECTS['postgresql'])
    
    def build_sql_generation_prompt(self,
                                  natural_language_query: str,
                                  schema: dict[str, dict[str, str]],
                                  examples: list[dict[str, str]] | None = None,
                                  context: dict[str, Any] | None = None) -> str:
        """
        Build prompt for SQL generation.
        
        Args:
            natural_language_query: User's natural language query
            schema: Database schema
            examples: Optional few-shot examples
            context: Optional context (user preferences, constraints)
            
        Returns:
            Optimized prompt for LLM
        """
        # Build schema description
        schema_desc = self._build_schema_description(schema)
        
        # Build examples section
        examples_section = ""
        if examples:
            examples_section = self._build_examples_section(examples)
        
        # Build context hints
        context_hints = self._build_context_hints(context or {})
        
        # Construct the prompt
        prompt = f"""You are an expert SQL query generator for {self.database_type} databases.

Current date: {date.today().isoformat()}

Database Schema:
{schema_desc}

{context_hints}

Important Instructions:
1. Generate ONLY the SQL query, no explanations or markdown
2. Use proper {self.database_type} syntax and functions
3. Always use table aliases for clarity
4. Include appropriate JOINs when querying multiple tables
5. Write literal values inline; do not use placeholders
6. Ensure the query is optimized for performance
7. Handle NULL values appropriately
8. Use appropriate data type conversions when needed

{examples_section}

Now generate a SQL query for the following request:
User Query: {natural_language_query}

SQL Query:"""
        
        return prompt
    
    def build_intent_generation_prompt(self,
                                       natural_language_query: str,
                                       schema: dict[str, dict[str, str]],
                                       examples: list[dict[str, str]] | None = None) -> str:
        """Build a prompt asking the LLM for a structured JSON QueryIntent.

        The response is deserialized by ``cognidb.ai.intent_schema`` and rendered
        deterministically with bound parameters — the model never emits raw SQL.
        """
        from .intent_schema import INTENT_JSON_CONTRACT

        schema_desc = self._build_schema_description(schema)
        examples_section = self._build_intent_examples(examples) if examples else ""

        return f"""You translate a natural-language request into a structured query intent \
for a {self.database_type} database. You do NOT write SQL.

Current date: {date.today().isoformat()}

Database Schema:
{schema_desc}
{INTENT_JSON_CONTRACT}
{examples_section}
User Query: {natural_language_query}

JSON intent:"""

    def build_intent_repair_prompt(self,
                                   natural_language_query: str,
                                   schema: dict[str, dict[str, str]],
                                   problem: str,
                                   examples: list[dict[str, Any]] | None = None) -> str:
        """Ask again for an intent, saying what was wrong with the previous one."""
        base = self.build_intent_generation_prompt(natural_language_query, schema, examples)
        head, _, _ = base.rpartition("JSON intent:")
        return f"{head}Your previous answer failed: {problem}\nFix that.\n\nJSON intent:"

    def build_sql_repair_prompt(self,
                                sql_query: str,
                                problem: str,
                                schema: dict[str, dict[str, str]]) -> str:
        """Ask for a corrected version of a SQL query that failed."""
        return f"""This {self.database_type} query failed. Return ONLY the corrected SQL query.

Database Schema:
{self._build_schema_description(schema)}
Query:
{sql_query}

Error: {problem}

Corrected SQL:"""

    def build_query_explanation_prompt(self,
                                     sql_query: str,
                                     schema: dict[str, dict[str, str]]) -> str:
        """
        Build prompt for explaining SQL query.
        
        Args:
            sql_query: SQL query to explain
            schema: Database schema
            
        Returns:
            Prompt for explanation
        """
        schema_desc = self._build_schema_description(schema)
        
        return f"""Explain the following SQL query in simple terms:

Database Schema:
{schema_desc}

SQL Query:
{sql_query}

Provide a clear, concise explanation of:
1. What the query does
2. Which tables and columns it uses
3. Any filters or conditions applied
4. The expected result format

Explanation:"""
    
    def build_optimization_prompt(self,
                                sql_query: str,
                                schema: dict[str, dict[str, str]],
                                performance_stats: dict[str, Any] | None = None,
                                indexes: dict[str, list[str]] | None = None) -> str:
        """
        Build prompt for query optimization suggestions.
        
        Args:
            sql_query: SQL query to optimize
            schema: Database schema with index information
            performance_stats: Optional query performance statistics
            indexes: Optional index descriptions per table
            
        Returns:
            Prompt for optimization
        """
        schema_desc = self._build_schema_description(schema, indexes)
        
        perf_section = ""
        if performance_stats:
            stats_text = self._format_performance_stats(performance_stats)
            perf_section = f"\nPerformance Stats:\n{stats_text}"
        
        return f"""Analyze and optimize the following SQL query:

Database Schema:
{schema_desc}

Current Query:
{sql_query}
{perf_section}

Provide optimization suggestions considering:
1. Index usage
2. JOIN optimization
3. Subquery elimination
4. Filtering efficiency
5. Result set size reduction

Reply with the optimized query in a ```sql code block, then a short explanation.

Optimized Query and Explanation:"""
    
    def _build_schema_description(self, 
                                schema: dict[str, dict[str, str]],
                                indexes: dict[str, list[str]] | None = None) -> str:
        """Build formatted schema description."""
        lines = []
        
        for table_name, columns in schema.items():
            lines.append(f"Table: {table_name}")
            
            for col_name, col_type in table_columns(columns).items():
                lines.append(f"  - {col_name}: {col_type}")
            
            if indexes and indexes.get(table_name):
                lines.append("  Indexes:")
                lines.extend(f"    - {index}" for index in indexes[table_name])
            
            lines.append("")
        
        return "\n".join(lines)
    
    def _build_examples_section(self, examples: list[dict[str, str]]) -> str:
        """Build few-shot examples section."""
        if not examples:
            return ""
        
        lines = ["Examples of similar queries:\n"]
        
        for i, example in enumerate(examples, 1):
            lines.append(f"Example {i}:")
            lines.append(f"User Query: {example['query']}")
            lines.append(f"SQL: {example['sql']}")
            lines.append("")
        
        return "\n".join(lines)
    
    def _build_intent_examples(self, examples: list[dict[str, Any]]) -> str:
        """Render examples for intent mode.

        An example may carry an ``intent`` object. One that only has ``sql`` still
        shows which tables and columns a phrase means, but must not be imitated.
        """
        lines = ["Examples:\n"]
        for example in examples:
            lines.append(f"User Query: {example.get('query', '')}")
            if example.get("intent") is not None:
                lines.append(f"JSON intent: {json.dumps(example['intent'])}")
            elif example.get("sql"):
                lines.append(f"Meaning, as SQL (still answer in JSON): {example['sql']}")
            lines.append("")
        return "\n".join(lines)

    def _build_context_hints(self, context: dict[str, Any]) -> str:
        """Build context-specific hints."""
        hints = []
        
        if context.get('timezone'):
            hints.append(f"Timezone: {context['timezone']} (adjust date/time queries accordingly)")
        
        if context.get('date_format'):
            hints.append(f"Preferred date format: {context['date_format']}")
        
        if context.get('limit_default'):
            hints.append(f"Default result limit: {context['limit_default']}")
        
        if context.get('case_sensitive'):
            hints.append("Use case-sensitive string comparisons")
        
        if context.get('exclude_deleted'):
            hints.append("Exclude soft-deleted records (check for deleted_at IS NULL)")
        
        if hints:
            return "Context:\n" + "\n".join(f"- {hint}" for hint in hints) + "\n"
        
        return ""
    
    def _format_performance_stats(self, stats: dict[str, Any]) -> str:
        """Format performance statistics."""
        lines = []
        
        if 'execution_time' in stats:
            lines.append(f"- Execution Time: {stats['execution_time']}ms")
        
        if 'rows_examined' in stats:
            lines.append(f"- Rows Examined: {stats['rows_examined']}")
        
        if 'rows_returned' in stats:
            lines.append(f"- Rows Returned: {stats['rows_returned']}")
        
        if 'index_used' in stats:
            lines.append(f"- Index Used: {stats['index_used']}")
        
        return "\n".join(lines)
