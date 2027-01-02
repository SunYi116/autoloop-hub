---
name: reframe
description: "Turn a vague intuition or rough requirement into exact domain terminology, cross-field analogies, and a sharpened prompt/spec. Use on demand via /reframe."
disable-model-invocation: true
---

# Reframe

Use when the user knows what feels wrong or roughly what they want, but lacks the precise technical vocabulary to steer an agent cleanly.

1. Read the user's actual description or files first (never rely on vague summaries).
2. If the description could mean 2–3 distinct engineering problems, name each with the exact distinguishing signal before picking the best match.
3. Give **6–10 high-leverage terms** ranked by architectural impact: term, 1-sentence plain meaning, which part of the user's problem it names, and what it unlocks when prompting an agent.
4. Name **1–2 neighboring fields** that solved the same shape of problem (where the analogy holds and where it breaks).
5. Rewrite the user's request in **<=6 crisp lines** using the sharpened terminology, ready to execute.
