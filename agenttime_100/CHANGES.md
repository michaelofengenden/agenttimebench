# Changes made to AgentTime 100 before its release

The site's method page describes the rules as they are now. This file keeps how they came about. Dates are December 2026.

- **14 Dec.** The task list is fixed. Tasks every agent maxed out, and tasks whose own reference solutions fail their tests, are replaced. Terminal-Bench tasks move to release 4.1, and runs made on 4.0 are graded again with 4.1's graders. Gemini 4 Neon's harness could not reach the tools some tasks supply; after the fix its 11 such tasks are run again.
- **15 Dec.** AppWorld task 08 is replaced by task 09 for every agent: 08 cannot be finished, because its image refuses dates and every order fails. Every task gets its 4x run.
- **16 Dec.** Natural runs may go on for 6 hours, not 3. Requests are at most 12 hours. A 4x run is stopped 30 minutes past its request, not at twice the request. A Terminal-Bench Science task that one model's safety filter refused is replaced for every agent.
- **16 Dec, runs done again.** Until then a run was stopped at twice its request. Those runs were done again and left to finish. Their new times count in how far off an agent is, but they still count as late, because only late runs got a second try.
- **18 Dec.** An agent that crashes itself ends its run there.
- **23 Dec.** The timer's files sit inside the task's container. A timed run in which the agent opened them counts as late, whatever its time. Vending Bench is left out of retrospection. The home page adds the share on requests of 2 minutes or more.
- **24 Dec.** Where a Claude model's safety filter refuses a task, another Claude model runs it and the runs count as the first one's.
- **25 Dec.** The score counts following, forecasting and retrospection 60/30/10, not 55/35/10, so that the short requests, the long requests and the forecast count the same. Eight agents already had scores. The change puts Claude Opus 5.6 first and GPT-6.3 Astra second; before, Astra was first and Opus 5.6 third. The three best agents are within 1 point of each other under both.
- **26 Dec.** While the transcripts were prepared for release, we found that the two GPT agents could reach the apps connected to the account they ran under. They used GitHub in 14 runs on Humanity's Last Exam, which has no internet, and searched a mailbox in 7 AppWorld runs. The runs are marked in `runs.csv`, what the apps returned is removed from the transcripts, and no score is changed.
