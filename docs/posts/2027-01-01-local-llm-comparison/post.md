# Local LLM comparison

- **Date:** 2027-01-01
- **Status:** published
- **Published:** https://lnkd.in/p/gaCnHBbs
- **Covers:** gpt-oss 20B vs. Qwen4 35B as the Hermes orchestrator (comparison only; README Section 5.1 still lists gpt-oss)
- **Image:** image.png (source: image.svg)

---

Tokens per second is the wrong metric for choosing an agent orchestrator.

I benchmarked two open models on my self-hosted agent stack: gpt-oss 20B, the current orchestrator, and Qwen4 35B. Five reasoning configurations, 715 scored runs, 64K context.

gpt-oss generates 39% more tokens per second. The median agent task still took 11.4 seconds on both.

What separated them:

→ Agent tasks completed: Qwen4 23 of 23, gpt-oss 18 of 23.

→ Tool calls for the same tasks: Qwen4 98 with no errors, gpt-oss 184 with 21 errors.

→ False premises rejected: Qwen4 24 of 24, gpt-oss 16 of 24.

The most expensive failure was not a wrong number. In one run, gpt-oss reported a file as created and never wrote it. An orchestrator that reports work it did not do breaks every step after it.

What this does not show:

→ That Qwen4 does not hallucinate. It rejected every false premise and sometimes added a wrong detail while doing so.

→ A general ranking. This is one workload, and the migration is not done: running a second runtime next to Ollama has its own cost.

Full table, configuration and failure analysis:
https://rizzoadm.github.io/blog/posts/local-llm-comparison/

#LocalAI #SelfHosted #LLM #AIAgents #LLMOps
