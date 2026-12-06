#!/usr/bin/env bash
# Report which LLM credential variables are SET (names only, never values).
for name in EXPLABS_API_KEY OPENAI_API_KEY ANTHROPIC_API_KEY AZURE_OPENAI_API_KEY AZURE_OPENAI_ENDPOINT GEMINI_API_KEY \
            GOOGLE_API_KEY MISTRAL_API_KEY GROQ_API_KEY OPENROUTER_API_KEY DEEPSEEK_API_KEY TOGETHER_API_KEY \
            GITHUB_TOKEN OLLAMA_HOST; do
  if [[ -n "${!name:-}" ]]; then echo "$name=SET"; fi
done
command -v ollama >/dev/null && echo "ollama binary present"
echo "(scan complete)"
