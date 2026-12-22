# Person-decided member reassignment

A filename or source row can misstate a member's polarity or chromatography.
The normal attribution lease still refuses another unit's inputs. A narrowly
scoped exception is available only when all of the following hold:

1. A v2 triage keeps the exact row and archive/member under its intended unit.
2. Its scoped `name_token_disputed` flag names the row or member, and the row's
   person evidence uses `name_token_disputed` or `answer to name_token_disputed`,
   or cites the answer as `name_token_disputed (review log entry N)` or
   `review log entry N (name_token_disputed)`. A row that cites
   entries cites the latest answer about the member, and no entry but applied
   answers about it. An answer recorded later on a payload that is ready again
   counts too. With no sibling giving the member away, the dispute was settled
   inside its own unit: no exception is asked for, whatever the wording.
3. The original question names that same row/member with the same sample, role,
   polarity and chromatography. A named person's conversation answer to that
   question is present in the verified review-log hash chain.
4. A subsequent ancestral revision is caused by that answer. Later unrelated
   revisions are allowed; a newer relevant answer cannot silently revive old consent.
5. The latest sibling payloads no longer keep the member; a sibling explicitly
   excludes that exact row/member with `belongs_to_unit` naming its new owner.
6. The campaign manifest freezes `person_member_reassignment_request` alongside
   the exact triage and selection hashes. An older approval without it is not
   silently upgraded.

The request is derived from existing evidence, not entered as a free-standing
MCP override. Interactive recomputes it before selection and again at the
attribution gate. The gate requires the exact input declaration and curated
lineage for that member. A same-named file in another folder/archive, another row,
another unit, or a bare flag cannot borrow the exception. Logical children keep
only requests for their own selected members.

The original file name, source metadata and raw headers are not rewritten.
Header disagreement still holds the unit. Biological-sample coverage, blanks-only
refusals and other members' attribution checks remain in force. The coverage
record lists the applied reassignment and its original answer provenance.

This feature does not record an answer, approve or restart a campaign, change
pins, download data or modify an existing ledger. Use a newly reviewed plan and
approval after the matching Campaign and Interactive revisions are available.
Actual answers and local evidence stay outside public source; tests use
synthetic review logs and in-memory archives only.
