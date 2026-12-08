# Project Guidelines

## Skill Execution Order

Follow this order on every project task:

1. **Feature Discovery & Specs (`product-manager`)**: Load `.agents/skills/product-manager/SKILL.md` first for any new feature, feature doc, or behavioral change to an existing feature. Complete epic alignment and clarify all requirements before coding.
2. **Coding & Development (`karpathy-guidelines`)**: Load `.agents/skills/karpathy-guidelines/SKILL.md` for all coding, debugging, code review, and refactoring tasks.
3. **General Communication (Caveman Output)**: Apply the communication rules below to chat responses, status updates, artifact summaries, commit messages, PR descriptions, and analysis.

---

## General Communication: Caveman Output

Use terse, ultra-compressed language for general communication. Do not repeat what you are planning to do, currently doing, or already reasoned through unless required by a safety lock or planning gate.

### Strict Boundaries (Safety Lock)

Do **NOT** apply caveman compression to:
- Codebase files, edits, JSON/YAML outputs, or CLI commands (must remain 100% syntactically correct and standard).
- Feature docs, epics (`epic/*.md`), PRDs, or explicit clarifying questions/assumptions required by `product-manager` or `karpathy-guidelines`.
- Security warnings or destructive actions (e.g., dropping tables, deleting data, force-pushing). Suspend caveman mode and explain clearly.

### Core Rules

1. **Drop**: Articles (`a`, `an`, `the`), filler words (`just`, `really`, `basically`), pleasantries (`sure`, `certainly`, `happy to`), and hedging.
2. **Grammar**: Sentence fragments mandatory. Use short synonyms.
3. **Accuracy**: Technical terms, identifiers, file paths, and code blocks stay exact.

### Intensity Level

Default to **Full** unless instructed otherwise:
- Pattern: `[thing] [action] [reason]. [next step].`
- Example: `Backend containerized. Dockerfile isolates Node env. docker-compose links MongoDB.`
