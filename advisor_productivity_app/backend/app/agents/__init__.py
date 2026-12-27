"""Advisor agents on the GA Microsoft Agent Framework (``Agent`` / ``Message`` / ``AgentResponse``).

Data order (COND-PRIV-02): ``Speech -> managed PII redaction -> LLM agents``. Every model-facing agent accepts only
:class:`~app.privacy.redacted.RedactedText` / :class:`~app.privacy.redacted.RedactedSegment`; the Speech agent is the
only component that ever holds recognised (raw) text and it hands it straight to the PII service.

The package intentionally imports nothing eagerly: the Speech agent lazily loads the native SDK and every other agent
needs a runtime, so importing a single agent module must not drag the rest in.
"""
