# Meeting 13: Stress tests, evaluation and safe operation

**Date:** 2026-11-30 | **Attendees:** Tord & Steffen | **Format:** Teams

Long working session towards the exam delivery. We ran the two stress tests: a prompt
injection hidden in an event text, and a failure of the services the page depends on
(Entur and Yr). Both found weaknesses, which we repaired and tested again. We built the
evaluation harness with a labelled test set; its first version found four real defects,
which we fixed before scoring again. We added a kill switch that stops the pipeline and
keeps the last good published list live, and decided that suspected prompt injections are
never shown publicly. Following the demonstration feedback, we handled the same event
listed with different times, and added human review of suspected injections on the admin
page. The prompt log was updated with the demo feedback and the QA rounds.
