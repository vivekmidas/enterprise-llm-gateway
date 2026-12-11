---
name: karpathy-guidelines
description: >-
  Core coding invariants (think first, simplicity, surgical edits, goal-driven
  verification). Already inlined in root AGENTS.md—load ONLY when explicitly
  requested by the user for a formal Karpathy-style audit.
license: MIT
---

# Karpathy Coding Audit Checklist

Core rules auto-load via root [AGENTS.md](../../../AGENTS.md). Use this checklist only for explicit audits:

1. **Assumptions Surfaced**: Ambiguities asked upfront; tradeoffs named; simpler alternatives proposed where warranted.
2. **Minimal & Readable**: No speculative abstractions, single-use wrappers, or unrequested config flags; bloated logic rewritten compactly with clear explanatory comments on non-obvious reasoning.
3. **Surgical Diff**: Every changed line traces to the user request; existing file style preserved; only self-created unused imports/helpers removed; pre-existing dead code noted rather than deleted silently.
4. **Verified Goals**: Concrete `[Step] -> verify: [check]` criteria executed and confirmed green before completion.
