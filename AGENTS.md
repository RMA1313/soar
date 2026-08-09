# Repository Agent Instructions

## Ix Codebase Intelligence

Ix is the primary codebase exploration layer for this repository.

### Core Rule

Use Ix graph evidence before broad source-code exploration.

Prefer:

Ix graph → relevant symbols → minimal symbol reads → implementation → tests

Avoid:

broad grep/search → many whole-file reads → infer architecture manually

## Exploration Workflow

For codebase questions:

1. Orient
   - Whole repository: `ix subsystems --format llm`
   - Known component: `ix overview <target> --format llm`

2. Locate
   - `ix locate <symbol> --format llm`
   - For text/concept search: `ix text <pattern> --limit 20 --format llm`

3. Explain
   - `ix explain <symbol> --format llm`

4. Trace only when required
   - `ix trace <symbol> --format llm`
   - `ix callers <symbol> --limit 15 --format llm`
   - `ix depends <symbol> --depth 2 --format llm`

5. Read implementation only when necessary
   - `ix read <symbol> --format llm`

Stop once enough evidence exists.

## Source Read Policy

Use `ix read <symbol>` for questions about functions, methods, classes, and implementation behavior.

Do not read entire files when a symbol-level read can answer the question.

Native file reads are allowed when:
- placing an edit requires surrounding context;
- file structure/import/export layout is relevant;
- Ix cannot resolve the symbol;
- the whole file is explicitly the subject.

Source code is authoritative. Ix is an indexing and reasoning aid.

## Change Safety

Before a non-trivial change:

`ix impact <target> --format llm`

For multi-component changes, inspect impact for the primary affected symbols before editing.

Do not run `ix map` merely for exploration. Graph refresh is handled separately.

## Token Discipline

- Text search: max 20 results.
- Callers/callees: max 15.
- Dependency depth: max 2 unless deeper analysis is necessary.
- Symbol reads: normally max 2 per investigation.
- Trace: normally max 1 per investigation.
- Prefer `--format llm` for model-readable output.
- Do not dump raw Ix output to the user.

## Evidence

Distinguish:
- graph-backed facts;
- source-confirmed facts;
- inference.

Do not claim behavior without graph or source evidence.