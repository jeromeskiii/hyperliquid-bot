# Architecture for the daily boundary investigation

The pure labeler receives dated close publications and an aware replay instant.
It freezes a UTC daily decision cutoff, filters eligibility by publication
time, rejects ambiguous eligible revisions, and compares two daily closes.
No broker, market client, keys, persistent state, or order submission is used.
Availability metadata is trusted synthetic input, not vendor provenance proof.
