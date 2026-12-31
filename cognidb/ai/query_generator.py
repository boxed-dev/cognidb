"""Query generator using LLM with advanced features."""

from __future__ import annotations

import logging
import re
from typing import Any

from ..core.exceptions import CogniDBError, IntentError, ModelError, TranslationError
from ..core.query_intent import QueryIntent
from ..security.sanitizer import InputSanitizer
from .intent_schema import UnanswerableError, intent_from_json
from .llm_manager import LLMManager
from .prompt_builder import PromptBuilder

logger = logging.getLogger(__name__)


def _reason(error: Exception) -> str:
    """Why a model call failed, in words that are safe to show to an end user."""
    if isinstance(error, CogniDBError) and not isinstance(error, ModelError):
        return str(error)  # our own message, such as a spending limit
    logger.warning("Model request failed: %r", error)
    return "the language model request failed; see the log for details"


_SQL_BLOCK_RE = re.compile(r"```(?:\w+)?[ \t]*\r?\n(.*?)```", re.DOTALL)


class QueryGenerator:
    """
    Generates SQL queries from natural language using LLM.
    
    Features:
    - Natural language to SQL conversion
    - Query intent parsing
    - Schema-aware generation
    - Query validation and correction
    - Caching for repeated queries
    """
    
    def __init__(self,
                 llm_manager: LLMManager,
                 database_type: str = 'postgresql'):
        """
        Initialize query generator.
        
        Args:
            llm_manager: LLM manager instance
            database_type: Type of database
        """
        self.llm_manager = llm_manager
        self.database_type = database_type
        self.prompt_builder = PromptBuilder(database_type)
        self.sanitizer = InputSanitizer()
    
    def generate_sql(self,
                    natural_language_query: str,
                    schema: dict[str, dict[str, str]],
                    examples: list[dict[str, str]] | None = None,
                    context: dict[str, Any] | None = None) -> str:
        """
        Generate SQL from natural language query.
        
        Args:
            natural_language_query: User's query in natural language
            schema: Database schema
            examples: Optional few-shot examples
            context: Optional context information
            
        Returns:
            Generated SQL query
            
        Raises:
            TranslationError: If SQL generation fails
        """
        # Sanitize input
        sanitized_query = self.sanitizer.sanitize_natural_language(natural_language_query)
        
        # Build prompt
        prompt = self.prompt_builder.build_sql_generation_prompt(
            sanitized_query,
            schema,
            examples,
            context
        )
        
        # Generate SQL
        try:
            response = self.llm_manager.generate(prompt)
            sql_query = self._extract_sql(response.content)
            
            if not self._is_valid_sql(sql_query):
                raise TranslationError("Generated SQL is invalid")
            
            return sql_query
            
        except Exception as e:
            raise TranslationError(f"Failed to generate SQL: {_reason(e)}") from e
    
    def generate_intent(self,
                       natural_language_query: str,
                       schema: dict[str, dict[str, str]],
                       examples: list[dict[str, str]] | None = None) -> QueryIntent:
        """Generate a structured QueryIntent from natural language (intent mode).

        The LLM emits a JSON intent (never raw SQL); it is deserialized fail-closed
        and later rendered with bound parameters. This is the secure default path.

        Raises:
            TranslationError: If generation or intent parsing fails.
        """
        sanitized_query = self.sanitizer.sanitize_natural_language(natural_language_query)
        return self._intent_from(self.prompt_builder.build_intent_generation_prompt(
            sanitized_query, schema, examples
        ))

    def repair_intent(self,
                     natural_language_query: str,
                     problem: str,
                     schema: dict[str, dict[str, str]],
                     examples: list[dict[str, str]] | None = None) -> QueryIntent:
        """Ask once more for an intent, telling the model what was wrong."""
        sanitized_query = self.sanitizer.sanitize_natural_language(natural_language_query)
        return self._intent_from(self.prompt_builder.build_intent_repair_prompt(
            sanitized_query, schema, problem, examples
        ))

    def repair_sql_with_error(self,
                             sql_query: str,
                             problem: str,
                             schema: dict[str, dict[str, str]]) -> str:
        """Ask for a corrected version of a failed free-form SQL query."""
        prompt = self.prompt_builder.build_sql_repair_prompt(sql_query, problem, schema)
        return self._extract_sql(self.llm_manager.generate(prompt).content)

    def _intent_from(self, prompt: str) -> QueryIntent:
        try:
            content = self.llm_manager.generate(prompt).content
        except Exception as e:
            raise TranslationError(f"Failed to generate query intent: {_reason(e)}") from e
        try:
            return intent_from_json(content)
        except UnanswerableError as e:
            raise TranslationError(f"This question cannot be answered: {e}") from e
        except ValueError as e:
            raise IntentError(f"Failed to generate query intent: {e}") from e
    
    def explain_query(self,
                     sql_query: str,
                     schema: dict[str, dict[str, str]]) -> str:
        """
        Generate natural language explanation of SQL query.
        
        Args:
            sql_query: SQL query to explain
            schema: Database schema
            
        Returns:
            Natural language explanation
        """
        prompt = self.prompt_builder.build_query_explanation_prompt(sql_query, schema)
        
        try:
            response = self.llm_manager.generate(prompt)
            return response.content
        except Exception as e:
            return f"Could not generate explanation: {_reason(e)}"
    
    def optimize_query(self,
                      sql_query: str,
                      schema: dict[str, dict[str, str]],
                      performance_stats: dict[str, Any] | None = None,
                      indexes: dict[str, list[str]] | None = None) -> tuple[str, str]:
        """
        Suggest an optimized version of a SQL query. The suggestion is not executed.
        
        Args:
            sql_query: SQL query to optimize
            schema: Database schema
            performance_stats: Optional performance statistics
            indexes: Optional index descriptions per table
            
        Returns:
            Tuple of (optimized_query, explanation)

        Raises:
            TranslationError: If the model call fails or returns no SQL.
        """
        prompt = self.prompt_builder.build_optimization_prompt(
            sql_query, schema, performance_stats, indexes
        )
        try:
            content = self.llm_manager.generate(prompt).content
        except Exception as e:
            raise TranslationError(f"Could not optimize: {_reason(e)}") from e

        block = _SQL_BLOCK_RE.search(content)
        if not block:
            raise TranslationError("Could not optimize: the model returned no SQL")
        return block.group(1).strip(), content.replace(block.group(0), "").strip()
    
    def suggest_queries(self,
                       partial_query: str,
                       schema: dict[str, dict[str, str]],
                       num_suggestions: int = 3) -> list[str]:
        """
        Generate query suggestions based on partial input.
        
        Args:
            partial_query: Partial natural language query
            schema: Database schema
            num_suggestions: Number of suggestions to generate
            
        Returns:
            List of suggested queries
        """
        prompt = (
            f"Based on the database schema and partial query, "
            f"suggest {num_suggestions} complete queries."
            f"""

Database Schema:
{self.prompt_builder._build_schema_description(schema)}

Partial Query: {partial_query}

Generate {num_suggestions} relevant query suggestions that complete or expand on the partial query.
Format each suggestion on a new line starting with "- ".

Suggestions:"""
        )

        try:
            response = self.llm_manager.generate(prompt)
            
            # Extract suggestions
            suggestions = []
            for line in response.content.split('\n'):
                if line.strip().startswith('- '):
                    suggestion = line.strip()[2:].strip()
                    if suggestion:
                        suggestions.append(suggestion)
            
            return suggestions[:num_suggestions]
            
        except Exception:
            return []
    
    def _extract_sql(self, llm_response: str) -> str:
        """Extract SQL query from LLM response."""
        block = _SQL_BLOCK_RE.search(llm_response)
        if block:
            llm_response = block.group(1)
        
        # Clean up the response
        sql_query = llm_response.strip()
        
        # Remove any leading/trailing quotes
        if sql_query.startswith('"') and sql_query.endswith('"'):
            sql_query = sql_query[1:-1]
        elif sql_query.startswith("'") and sql_query.endswith("'"):
            sql_query = sql_query[1:-1]
        
        return sql_query.strip()
    
    def _is_valid_sql(self, sql_query: str) -> bool:
        """Basic SQL validation."""
        if not sql_query or not sql_query.strip():
            return False
        
        # Only tells SQL from prose; the AST guard decides what may run.
        first_word = sql_query.lstrip("( \n\t").split(None, 1)[0].upper()
        return first_word in {"SELECT", "WITH", "INSERT", "UPDATE", "DELETE"}
