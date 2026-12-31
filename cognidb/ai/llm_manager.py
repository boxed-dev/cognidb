"""LLM manager with multi-provider support and cost tracking."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from ..config.settings import LLMConfig, LLMProvider
from ..core.exceptions import CogniDBError, RateLimitError
from ..core.interfaces import CacheProvider
from .cost_tracker import CostTracker
from .providers import (
    AnthropicProvider,
    AzureOpenAIProvider,
    HuggingFaceProvider,
    LocalProvider,
    OpenAIProvider,
)

logger = logging.getLogger(__name__)

# USD per million tokens (input, output). The longest matching prefix wins, so dated
# snapshots such as "gpt-4o-2024-08-06" are priced too. Override with llm.input_price
# and llm.output_price. Checked 2026-12-31.
PRICES: dict[str, tuple[float, float]] = {
    "gpt-6-luna": (0.10, 0.50),
    "gpt-6-sol": (2.00, 10.00),
    "gpt-5.4-mini": (0.75, 4.50),
    "gpt-5.4-nano": (0.20, 1.25),
    "gpt-5.2-pro": (21.00, 168.00),
    "gpt-5.2": (1.75, 14.00),
    "gpt-5.1": (1.25, 10.00),
    "gpt-5-mini": (0.25, 2.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1": (2.00, 8.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gpt-4-turbo": (10.00, 30.00),
    "gpt-4": (30.00, 60.00),
    "gpt-3.5-turbo": (0.50, 1.50),
    "claude-fable-5-2": (8.00, 40.00),
    "claude-fable-5": (10.00, 50.00),
    "claude-opus-5-6": (4.00, 20.00),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-opus-5": (5.00, 25.00),
    "claude-opus-4-8": (5.00, 25.00),
    "claude-opus-4-7": (5.00, 25.00),
    "claude-opus-4-6": (5.00, 25.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-haiku-4-5": (1.00, 5.00),
}
# For an unlisted model, assume an expensive one so the daily limit errs towards stopping.
UNKNOWN_PRICE = (10.00, 50.00)


class InMemoryCache(CacheProvider):
    """Thread-safe least-recently-used cache with a time limit per entry."""

    def __init__(self, max_entries: int = 512):
        self._entries: OrderedDict[str, tuple[float | None, Any]] = OrderedDict()
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._hits = self._misses = 0

    def get(self, key: str) -> Any | None:
        with self._lock:
            expires, value = self._entries.get(key, (0.0, None))
            if expires is not None and expires <= time.monotonic():
                self._entries.pop(key, None)
                self._misses += 1
                return None
            self._entries.move_to_end(key)
            self._hits += 1
            return value

    def set(self, key: str, value: Any, ttl: int | None = None) -> bool:
        with self._lock:
            self._entries[key] = (None if ttl is None else time.monotonic() + ttl, value)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
        return True

    def delete(self, key: str) -> bool:
        with self._lock:
            return self._entries.pop(key, None) is not None

    def clear(self) -> bool:
        with self._lock:
            self._entries.clear()
        return True

    def get_stats(self) -> dict[str, Any]:
        with self._lock:
            return {"entries": len(self._entries), "hits": self._hits, "misses": self._misses}


@dataclass
class LLMResponse:
    """LLM response container."""
    content: str
    model: str
    provider: str
    usage: dict[str, int]
    cost: float
    latency: float
    cached: bool = False


class LLMManager:
    """
    Manages LLM interactions with multiple providers.
    
    Features:
    - Multi-provider support
    - Cost tracking and limits
    - Rate limiting
    - Response caching
    - Token usage tracking
    """
    
    def __init__(self,
                 config: LLMConfig,
                 cache_provider: CacheProvider | None = None,
                 cache_ttl: int = 7200,
                 usage_path: str | None = None):
        """
        Initialize LLM manager.
        
        Args:
            config: LLM configuration
            cache_provider: Optional cache provider for response caching
            cache_ttl: Seconds to keep a cached response
            usage_path: File for the daily cost record (default ~/.cognidb/usage.json)
        """
        self.config = config
        self.cache = cache_provider
        self.cache_ttl = cache_ttl
        self.cost_tracker = CostTracker(
            max_daily_cost=config.max_cost_per_day, storage_path=usage_path
        )
        # Deliberately a single provider: failing over to another vendor would send it
        # this one's API key, and the caller's schema and question, unasked.
        self.primary_provider = self._create_provider(config.provider, config)
        
        # Rate limiting
        self._lock = threading.Lock()
        self._request_times: list[float] = []
    
    def generate(self, 
                 prompt: str,
                 system_prompt: str | None = None,
                 max_tokens: int | None = None,
                 temperature: float | None = None,
                 use_cache: bool = True) -> LLMResponse:
        """
        Generate response from LLM.
        
        Args:
            prompt: User prompt
            system_prompt: System prompt (overrides config)
            max_tokens: Maximum tokens (overrides config)
            temperature: Temperature (overrides config)
            use_cache: Whether to use cached responses
            
        Returns:
            LLM response
            
        Raises:
            RateLimitError: If rate limit exceeded
            CogniDBError: If generation fails
        """
        params: dict[str, Any] = {
            'prompt': prompt,
            'system_prompt': system_prompt or self.config.system_prompt,
            'max_tokens': max_tokens or self.config.max_tokens,
            'temperature': self.config.temperature if temperature is None else temperature
        }
        cache_key = self._generate_cache_key(params)
        if use_cache and self.cache:
            cached = self.cache.get(cache_key)
            if cached:
                return LLMResponse(**{**cached, 'cached': True, 'cost': 0.0})

        if self.cost_tracker.is_limit_exceeded():
            raise CogniDBError("Daily cost limit exceeded")
        self._take_rate_limit_slot()
        
        start_time = time.time()
        response = self.primary_provider.generate(**params)
        response['provider'] = self.primary_provider.name
        response['latency'] = time.time() - start_time
        response['cost'] = self._calculate_cost(response['usage'], response['model'])
        self.cost_tracker.track_usage(response['cost'], response['usage'], response['model'])
        
        if use_cache and self.cache:
            self.cache.set(cache_key, dict(response), ttl=self.cache_ttl)
        return LLMResponse(**response)
    
    def generate_with_examples(self,
                             prompt: str,
                             examples: list[dict[str, str]],
                             **kwargs) -> LLMResponse:
        """
        Generate response with few-shot examples.
        
        Args:
            prompt: User prompt
            examples: List of input/output examples
            **kwargs: Additional generation parameters
            
        Returns:
            LLM response
        """
        # Build prompt with examples
        formatted_prompt = self._format_with_examples(prompt, examples)
        return self.generate(formatted_prompt, **kwargs)
    
    def stream_generate(self,
                       prompt: str,
                       callback,
                       **kwargs):
        """
        Stream generation with callback.
        
        Args:
            prompt: User prompt
            callback: Function called with each token
            **kwargs: Additional generation parameters
        """
        if not self.config.enable_streaming:
            raise CogniDBError("Streaming not enabled in configuration")
        
        # Check if provider supports streaming
        if not hasattr(self.primary_provider, 'stream_generate'):
            raise CogniDBError("Provider does not support streaming")
        
        # Stream from provider
        self.primary_provider.stream_generate(prompt, callback, **kwargs)
    
    def get_usage_stats(self) -> dict[str, Any]:
        """Get usage statistics."""
        return {
            'total_cost': self.cost_tracker.get_total_cost(),
            'daily_cost': self.cost_tracker.get_daily_cost(),
            'token_usage': self.cost_tracker.get_token_usage(),
            'request_count': self.cost_tracker.get_request_count(),
            'cache_stats': self.cache.get_stats() if self.cache else None
        }
    
    def _create_provider(self, provider_type: LLMProvider, config: LLMConfig):
        """Create LLM provider instance."""
        if provider_type == LLMProvider.OPENAI:
            return OpenAIProvider(config)
        elif provider_type == LLMProvider.ANTHROPIC:
            return AnthropicProvider(config)
        elif provider_type == LLMProvider.AZURE_OPENAI:
            return AzureOpenAIProvider(config)
        elif provider_type == LLMProvider.HUGGINGFACE:
            return HuggingFaceProvider(config)
        elif provider_type == LLMProvider.LOCAL:
            return LocalProvider(config)
        else:
            raise ValueError(f"Unknown provider: {provider_type}")
    
    def _take_rate_limit_slot(self) -> None:
        """Record a request, or raise when this minute's allowance is used up."""
        with self._lock:
            now = time.monotonic()
            self._request_times = [t for t in self._request_times if t > now - 60]
            if len(self._request_times) >= self.config.max_queries_per_minute:
                retry_after = 60 - (now - self._request_times[0])
                raise RateLimitError(
                    f"Rate limit exceeded ({self.config.max_queries_per_minute}/min)",
                    retry_after=max(1, int(retry_after))
                )
            self._request_times.append(now)
    
    def _generate_cache_key(self, params: dict[str, Any]) -> str:
        """Hash everything that can change the answer."""
        parts = [
            self.config.provider.value,
            self.config.base_url,
            self.config.azure_deployment or self.config.model_name,
            params,
        ]
        digest = hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()
        return f"llm:{digest}"
    
    def _calculate_cost(self, usage: dict[str, int], model: str) -> float:
        """Estimate the cost of a request in USD."""
        prices = self._prices(model)
        return (
            usage.get('prompt_tokens', 0) * prices[0]
            + usage.get('completion_tokens', 0) * prices[1]
        ) / 1_000_000

    def _prices(self, model: str) -> tuple[float, float]:
        config = self.config
        if config.input_price is not None or config.output_price is not None:
            return config.input_price or 0.0, config.output_price or 0.0
        if config.provider in (LLMProvider.LOCAL, LLMProvider.HUGGINGFACE) or config.base_url:
            return 0.0, 0.0
        matches = [name for name in PRICES if model.startswith(name)]
        if matches:
            return PRICES[max(matches, key=len)]
        logger.warning(
            "No price known for model %s; assuming $%.2f/$%.2f per million tokens. "
            "Set llm.input_price and llm.output_price.", model, *UNKNOWN_PRICE
        )
        return UNKNOWN_PRICE
    
    def _format_with_examples(self, prompt: str, examples: list[dict[str, str]]) -> str:
        """Format prompt with few-shot examples."""
        formatted_examples = []
        
        for example in examples:
            formatted_examples.append(
                f"Input: {example['input']}\nOutput: {example['output']}"
            )
        
        examples_text = "\n\n".join(formatted_examples)
        
        return f"""Here are some examples:

{examples_text}

Now, for the following input:
Input: {prompt}
Output:"""
