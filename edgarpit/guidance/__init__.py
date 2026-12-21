"""Forward-guidance extraction, normalisation, evaluation and labelling.

Phase 3 turns Item 2.02 press releases into ``raw.guidance`` records (decision
A-45): ``normalize`` parses amounts, units, metrics and fiscal periods,
``llm_extract`` calls the provider and enforces the evidence guard,
``regex_extract`` is the deterministic baseline, ``evaluate`` scores both
against the gold set, ``label`` is the labelling tool, ``run`` orchestrates an
extraction run, and ``cli_query`` / ``cli_eval`` are the command bodies for
``edgarpit guidance`` and ``edgarpit eval-guidance``. The module interfaces are
frozen by decision A-45 through A-50.
"""
