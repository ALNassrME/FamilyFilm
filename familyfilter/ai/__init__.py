"""AI layer (docs/DESIGN.md §5): engines (engine.py), answer schemas (schemas.py) and prompt
builders / answer interpreters (prompts.py).

Import the submodules directly, e.g. ``from familyfilter.ai import engine, prompts, schemas``.
Only ``engine.AnthropicEngine`` needs the optional ``anthropic`` package, and it imports it lazily.
"""
