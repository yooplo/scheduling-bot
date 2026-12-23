# Natural-language intent routing

Greetings, thanks, casual schedule questions, availability questions and
frequent read-only requests should never become event drafts. Recognize common
typos ("whats my plans for tomorrow"), conversational phrasing and polite
prefixes locally without an AI dependency. Read-only queries preserve actual
open event drafts; remove previously misclassified chatter/query drafts.
Unrecognized phrasing uses a bounded structured AI intent classifier rather
than defaulting all questions to event creation. A read-only interpretation
may query the authorized private calendar. Proposed unfamiliar mutations
require explicit confirmation of the interpreted request, expire in five
minutes and use existing safety/confirmation/conflict controls. Any new
request replaces the proposal. A failed/uncertain interpretation must not
create a draft from casual questions. Clear familiar scheduling forms and
short event titles retain the ordinary parsing path. Never trust model output
as executable code or allow model-generated arbitrary slash commands.

AI uses the existing text model by default; optional GROQ_INTENT_MODEL selects
a separate model for unfamiliar intent classification. Use GPT-OSS low
reasoning effort for short intent classification and the normal event parser
for actual field extraction.
