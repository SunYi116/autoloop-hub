---
name: unslop
description: "Single source of truth for stripping AI prose tells across Chinese and English reports, PPTs, coursework, papers, and messages. Rule numbers are permanent IDs. Use on demand via /unslop."
disable-model-invocation: true
---

# Unslop (Stable Rule IDs)

Edit drafts to remove AI stylistic fingerprints while preserving exact facts and tone. Rule numbers are permanent IDs; deleted rules leave gaps so downstream skills never drift.

1. No empty opening/closing filler ("综上所述", "总而言之", "希望对你有帮助", "Let me know if...").
2. No inflated AI buzzwords ("赋能", "抓手", "闭环" used as fluff, "delve", "pivotal", "underscore", "showcase", "testament", "landscape", "vibrant").
3. No forced triads (do not pad 2 real points into 3 just for symmetry).
4. No "not just X, but Y" / "不仅……而且……" dramatic contrast padding — state the direct claim.
5. No vague attributions ("研究表明", "业内普遍认为", "experts believe") without naming the exact source or data.
6. No bold-label echo ("**性能提升**：性能得到了显著提升……") — a lead-in must add new concrete information.
7. Prefer direct verbs ("是 / 有 / 改了") over weak nominalizations ("起到了……的作用 / 实现了对……的优化", "serves as / stands as").
8. Keep one consistent name per concept; never cycle synonyms for the same variable, module, or metric.
9. No decorative emojis in academic docs, lab reports, papers, or formal slides.
10. Keep numbers, signs (`-1°C`), units, and exact failure/caveat conditions verbatim; never round away awkward evidence.
