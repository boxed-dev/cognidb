"""LLM provider implementations."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any

from ..config.settings import LLMConfig
from ..core.exceptions import CogniDBError, ModelError


class LLMProvider(ABC):
    """Abstract base class for LLM providers."""
    
    def __init__(self, config: LLMConfig):
        self.config = config
        self.name = self.__class__.__name__

    def _sampling(self, temperature: float | None) -> dict[str, Any]:
        """Transformers arguments: greedy unless a temperature above zero is set."""
        chosen = self.config.temperature if temperature is None else temperature
        return {"do_sample": True, "temperature": chosen} if chosen else {"do_sample": False}
    
    @abstractmethod
    def generate(self, 
                prompt: str,
                system_prompt: str | None = None,
                max_tokens: int | None = None,
                temperature: float | None = None) -> dict[str, Any]:
        """
        Generate response from LLM.
        
        Returns:
            Dictionary with:
            - content: Generated text
            - model: Model used
            - usage: Token usage statistics
        """
        pass


class OpenAIProvider(LLMProvider):
    """OpenAI, or any server that speaks its Chat Completions protocol (``base_url``)."""
    
    def __init__(self, config: LLMConfig):
        super().__init__(config)
        self.name = "OpenAI"
        try:
            self.client = self._create_client()
        except ImportError:
            raise CogniDBError(
                "openai package required. Install with: pip install 'cognidb[openai]'"
            ) from None

    def _create_client(self) -> Any:
        from openai import OpenAI

        return OpenAI(
            # Local servers ignore the key, but the SDK insists on one.
            api_key=self.config.api_key or "not-needed",
            base_url=self.config.base_url,
            timeout=self.config.timeout,
            max_retries=self.config.retry_attempts,
        )

    @property
    def _model(self) -> str | None:
        return self.config.model_name

    def _request(
        self,
        prompt: str,
        system_prompt: str | None,
        max_tokens: int | None,
        temperature: float | None,
    ) -> dict[str, Any]:
        messages = [{"role": "user", "content": prompt}]
        if system_prompt:
            messages.insert(0, {"role": "system", "content": system_prompt})
        # OpenAI's newer models refuse `max_tokens`; compatible servers often know
        # nothing else.
        limit = "max_tokens" if self.config.base_url else "max_completion_tokens"
        request: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            limit: max_tokens or self.config.max_tokens,
        }
        chosen = self.config.temperature if temperature is None else temperature
        if chosen is not None:
            request["temperature"] = chosen
        return request
    
    def generate(self, 
                prompt: str,
                system_prompt: str | None = None,
                max_tokens: int | None = None,
                temperature: float | None = None) -> dict[str, Any]:
        """Generate response using the Chat Completions API."""
        try:
            response = self.client.chat.completions.create(
                **self._request(prompt, system_prompt, max_tokens, temperature)
            )
        except Exception as e:
            raise ModelError(f"{self.name} API error: {str(e)}") from e

        choice = response.choices[0]
        if not choice.message.content:
            reason = getattr(choice.message, "refusal", None) or choice.finish_reason
            raise CogniDBError(f"{self.name} returned no text ({reason})")
        if choice.finish_reason == "length":
            raise CogniDBError(f"{self.name} hit max_tokens before finishing; raise llm.max_tokens")
        usage = response.usage  # compatible servers may leave it out
        return {
            'content': choice.message.content,
            'model': response.model or self._model,
            'usage': {
                'prompt_tokens': usage.prompt_tokens if usage else 0,
                'completion_tokens': usage.completion_tokens if usage else 0,
                'total_tokens': usage.total_tokens if usage else 0
            }
        }
    
    def stream_generate(self,
                       prompt: str,
                       callback: Callable[[str], None],
                       system_prompt: str | None = None,
                       max_tokens: int | None = None,
                       temperature: float | None = None):
        """Stream generation, passing each piece of text to ``callback``."""
        try:
            stream = self.client.chat.completions.create(
                **self._request(prompt, system_prompt, max_tokens, temperature), stream=True
            )
            for chunk in stream:
                if chunk.choices and chunk.choices[0].delta.content:
                    callback(chunk.choices[0].delta.content)
        except Exception as e:
            raise ModelError(f"{self.name} streaming error: {str(e)}") from e


class AzureOpenAIProvider(OpenAIProvider):
    """Azure OpenAI: the same protocol, addressed by endpoint and deployment."""
    
    def __init__(self, config: LLMConfig):
        if not config.azure_endpoint or not config.azure_deployment:
            raise CogniDBError("Azure endpoint and deployment required")
        super().__init__(config)
        self.name = "AzureOpenAI"

    def _create_client(self) -> Any:
        from openai import AzureOpenAI

        return AzureOpenAI(
            api_key=self.config.api_key,
            api_version="2024-10-21",
            azure_endpoint=self.config.azure_endpoint or "",
            timeout=self.config.timeout,
            max_retries=self.config.retry_attempts,
        )

    @property
    def _model(self) -> str | None:
        return self.config.azure_deployment


class AnthropicProvider(LLMProvider):
    """Anthropic Claude provider implementation."""
    
    def __init__(self, config: LLMConfig):
        super().__init__(config)
        self.name = "Anthropic"
        
        try:
            from anthropic import Anthropic
        except ImportError:
            raise CogniDBError(
                "anthropic package required. Install with: pip install 'cognidb[anthropic]'"
            ) from None
        self.client = Anthropic(
            api_key=config.api_key,
            base_url=config.base_url,
            timeout=config.timeout,
            max_retries=config.retry_attempts
        )
    
    def generate(self, 
                prompt: str,
                system_prompt: str | None = None,
                max_tokens: int | None = None,
                temperature: float | None = None) -> dict[str, Any]:
        """Generate response using Anthropic API.

        ``temperature`` is accepted for interface compatibility but not sent: the API
        rejects sampling parameters.
        """
        request: dict[str, Any] = {
            "model": self.config.model_name,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens or self.config.max_tokens,
        }
        if system_prompt:  # an explicit None is an error, not "no system prompt"
            request["system"] = system_prompt
        try:
            response = self.client.messages.create(**request)
        except Exception as e:
            raise ModelError(f"Anthropic API error: {str(e)}") from e

        # Thinking blocks can come before the text.
        content = "".join(b.text for b in response.content if b.type == "text")
        if response.stop_reason == "refusal":
            raise CogniDBError("Anthropic declined this request")
        if response.stop_reason == "max_tokens":
            raise CogniDBError("Anthropic hit max_tokens before finishing; raise llm.max_tokens")
        if not content:
            raise CogniDBError(f"Anthropic returned no text ({response.stop_reason})")
        return {
            'content': content,
            'model': response.model,
            'usage': {
                'prompt_tokens': response.usage.input_tokens,
                'completion_tokens': response.usage.output_tokens,
                'total_tokens': response.usage.input_tokens + response.usage.output_tokens
            }
        }


class HuggingFaceProvider(LLMProvider):
    """HuggingFace provider implementation."""
    
    def __init__(self, config: LLMConfig):
        super().__init__(config)
        self.name = "HuggingFace"
        
        if not config.huggingface_model_id:
            raise CogniDBError("HuggingFace model ID required")
        
        try:
            from transformers import AutoTokenizer, pipeline
            # B615: huggingface_model_id is operator-supplied trusted config; pin
            # the revision at deploy time rather than hard-coding one in library code.
            self.tokenizer = AutoTokenizer.from_pretrained(  # nosec B615
                config.huggingface_model_id
            )
            self.pipeline = pipeline(
                "text-generation",
                model=config.huggingface_model_id,
                tokenizer=self.tokenizer,
                device=0 if self._has_gpu() else -1
            )
        except ImportError:
            raise CogniDBError(
                "transformers package required. Install with: pip install transformers torch"
            ) from None
    
    def generate(self, 
                prompt: str,
                system_prompt: str | None = None,
                max_tokens: int | None = None,
                temperature: float | None = None) -> dict[str, Any]:
        """Generate response using HuggingFace model."""
        # Combine system prompt and user prompt
        full_prompt = prompt
        if system_prompt:
            full_prompt = f"{system_prompt}\n\n{prompt}"
        
        try:
            # Count input tokens
            input_tokens = len(self.tokenizer.encode(full_prompt))
            
            # Generate
            outputs = self.pipeline(
                full_prompt,
                max_new_tokens=max_tokens or self.config.max_tokens,
                **self._sampling(temperature),
                return_full_text=False
            )
            
            generated_text = outputs[0]['generated_text']
            output_tokens = len(self.tokenizer.encode(generated_text))
            
            return {
                'content': generated_text,
                'model': self.config.huggingface_model_id,
                'usage': {
                    'prompt_tokens': input_tokens,
                    'completion_tokens': output_tokens,
                    'total_tokens': input_tokens + output_tokens
                }
            }
        except Exception as e:
            raise ModelError(f"HuggingFace generation error: {str(e)}") from e
    
    def _has_gpu(self) -> bool:
        """Check if GPU is available."""
        try:
            import torch
            return torch.cuda.is_available()
        except ImportError:
            return False


class LocalProvider(LLMProvider):
    """Local model provider implementation."""
    
    def __init__(self, config: LLMConfig):
        super().__init__(config)
        self.name = "Local"
        
        if not config.local_model_path:
            raise CogniDBError("Local model path required")
        
        # Initialize based on model type
        self._init_local_model()
    
    def _init_local_model(self):
        """Initialize local model based on type."""
        model_path = self.config.local_model_path
        
        if model_path.endswith('.gguf') or model_path.endswith('.ggml'):
            # llama.cpp model
            self._init_llamacpp()
        else:
            # Assume HuggingFace model
            self._init_transformers()
    
    def _init_llamacpp(self):
        """Initialize llama.cpp model."""
        try:
            from llama_cpp import Llama
            self.model = Llama(
                model_path=self.config.local_model_path,
                n_ctx=0  # the model's own context size; 2048 cannot hold a schema
            )
            self.model_type = 'llamacpp'
        except ImportError:
            raise CogniDBError(
                "llama-cpp-python required. Install with: pip install llama-cpp-python"
            ) from None
    
    def _init_transformers(self):
        """Initialize transformers model."""
        try:
            from transformers import AutoModelForCausalLM, AutoTokenizer
            # B615: local_model_path is an operator-supplied local filesystem path,
            # so from_pretrained loads from disk, not an unpinned Hub download.
            self.tokenizer = AutoTokenizer.from_pretrained(  # nosec B615
                self.config.local_model_path
            )
            self.model = AutoModelForCausalLM.from_pretrained(  # nosec B615
                self.config.local_model_path,
                device_map="auto"
            )
            self.model_type = 'transformers'
        except ImportError:
            raise CogniDBError(
                "transformers package required. Install with: pip install transformers torch"
            ) from None
    
    def generate(self, 
                prompt: str,
                system_prompt: str | None = None,
                max_tokens: int | None = None,
                temperature: float | None = None) -> dict[str, Any]:
        """Generate response using local model."""
        if self.model_type == 'llamacpp':
            return self._generate_llamacpp(prompt, system_prompt, max_tokens, temperature)
        else:
            return self._generate_transformers(prompt, system_prompt, max_tokens, temperature)
    
    def _generate_llamacpp(self, prompt, system_prompt, max_tokens, temperature):
        """Generate using llama.cpp."""
        full_prompt = prompt
        if system_prompt:
            full_prompt = f"{system_prompt}\n\n{prompt}"
        
        try:
            output = self.model(
                full_prompt,
                max_tokens=max_tokens or self.config.max_tokens,
                temperature=self._sampling(temperature).get("temperature", 0.0),
                stop=["</s>"]
            )
            
            return {
                'content': output['choices'][0]['text'],
                'model': 'local-llamacpp',
                'usage': {
                    'prompt_tokens': output['usage']['prompt_tokens'],
                    'completion_tokens': output['usage']['completion_tokens'],
                    'total_tokens': output['usage']['total_tokens']
                }
            }
        except Exception as e:
            raise ModelError(f"Local model generation error: {str(e)}") from e
    
    def _generate_transformers(self, prompt, system_prompt, max_tokens, temperature):
        """Generate using transformers."""
        full_prompt = prompt
        if system_prompt:
            full_prompt = f"{system_prompt}\n\n{prompt}"
        
        try:
            inputs = self.tokenizer(full_prompt, return_tensors="pt").to(self.model.device)
            input_tokens = inputs['input_ids'].shape[1]
            
            outputs = self.model.generate(
                **inputs,
                max_new_tokens=max_tokens or self.config.max_tokens,
                **self._sampling(temperature)
            )
            
            generated_text = self.tokenizer.decode(
                outputs[0][inputs['input_ids'].shape[1]:],
                skip_special_tokens=True
            )
            
            output_tokens = outputs[0].shape[0] - input_tokens
            
            return {
                'content': generated_text,
                'model': 'local-transformers',
                'usage': {
                    'prompt_tokens': input_tokens,
                    'completion_tokens': output_tokens,
                    'total_tokens': input_tokens + output_tokens
                }
            }
        except Exception as e:
            raise ModelError(f"Local model generation error: {str(e)}") from e