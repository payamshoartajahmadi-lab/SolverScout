# SolverScout — Experimental Protocol



**Status:** Proposed — must be committed before running experiments  

**Branch:** `feature/ela-v1`  

**Scope:** Phase 1 — Evaluation Harness



## 1. Research Question



For the problem instances and evaluation budgets targeted by SolverScout, does an automatic algorithm-selection policy outperform the Single Best Solver (SBS), and what proportion of the SBS-to-Virtual Best Solver (VBS) performance gap does it close?



The primary outcome is the performance of each policy on held-out problem instances. Passing software tests or demonstrating that the evaluation pipeline executes correctly does not answer this research question.



## 2. Benchmark and Problem Set



The initial benchmark is `examples/benchmark\_research.json`, with its associated problem definitions and `examples/references.json`.



It contains 36 deterministic continuous optimization instances:



- Four problem families: Sphere, Rosenbrock, Rastrigin, and Ackley.

- Three dimensions: 5, 10, and 20.

- Three generated instances per family and dimension.

- Known reference optima and corresponding reference solutions.



The existing instance-level `train`, `development`, and `test` labels do not provide the required family-independent evaluation. They will therefore not determine the scientific train/test split.



### Family-level evaluation



Use four-fold Leave-One-Problem-Family-Out evaluation:



1. Hold out one entire problem family.

2. Train and select policies using only the other three families.

3. Evaluate on all nine instances in the held-out family.

4. Repeat until each of the four families has served as the held-out family.



This produces 36 out-of-fold instance-level test results.



**Important limitation:** There are only four independent problem-family groups. Although 36 instance-level paired observations are available, instances within a family may be correlated. Results must therefore include per-family breakdowns and explicitly acknowledge the limited number of independent families. Claims must not be generalized to arbitrary unseen problem families.



## 3. Solvers and Random Seeds



Use the existing Mealpy solver catalog without adding solver families:



- `abc.original`

- `cma\_es.mealpy`

- `de.original`

- `pso.original`



Use at least 10 master seeds per solver-instance-budget combination. The existing research manifest provides 20 master seeds; the final number will be determined after the required runtime pilot, subject to the 24-hour experiment limit.



Solver configurations and software versions must be recorded. Do not change solver implementations or their existing execution contracts as part of this phase.



## 4. Evaluation Budgets and Runtime Limit



Evaluate two objective-evaluation budgets:



- 10,000 evaluations

- 20,000 evaluations



The 20,000-evaluation budget is the existing research-manifest budget. The 10,000-evaluation budget provides a lower-budget comparison.



The total evaluation budget must include all objective evaluations consumed by a policy, including:



- Preflight and problem profiling.

- ELA feature extraction, where applicable.

- Pilot or racing evaluations.

- Main optimization.

- Verification evaluations.



No policy may receive additional evaluations outside its declared total budget.



The existing 300-second per-run limit is the hard wall-clock cap. It includes policy overhead. Record objective evaluations and wall-clock time separately. A timeout or an unreached target must count as a failure to reach that target; it must not be silently excluded.



Before the full experiment, run a 20-run timing pilot. Use its measured runtime to estimate the complete experiment. The full experiment must fit within 24 hours of wall-clock time, using all available CPU cores. If the estimate exceeds this limit, reduce the number of seeds only as far as necessary, never below 10, and document the resulting run count.



## 5. Performance Metric



### 5.1 Primary metric: normalized regret



For instance \\(i\\), define:



\[

NR_i =

\frac{f_i^{best}-f_i^*}

     {f_i(0)-f_i^*}

\]



where:



- \\(f_i^{best}\\) is the best objective value found within the policy's total evaluation budget.

- \\(f_i^*\\) is the known optimum from the frozen reference data.

- \\(f_i(0)\\) is the objective value at the zero vector.



The zero vector is used as a fixed, reproducible reference point. It avoids introducing random calibration evaluations or additional policy overhead.



Interpretation:



- \\(NR=0\\): the known optimum was reached.

- \\(NR=0.10\\): 10% of the reference gap remains.

- \\(NR=1\\): no improvement over the zero-vector reference.

- \\(NR>1\\): worse than the reference point.



Do not clip values above 1. If the denominator is zero, negative, or numerically invalid, flag the instance as invalid for this normalization and document it. Do not silently discard it.



Compute \\(f_i(0)\\) from the frozen problem definition before policy evaluation. Do not expose \\(f_i(0)\\), \\(f_i^*\\), or reference solutions to selection policies.



### 5.2 Quality targets



The primary fixed-budget quality target is:



\[

NR \\leq 0.10

\]



A stricter secondary target is:



\[

NR \\leq 0.01

\]



Report the proportion of runs reaching each target.



These are pre-registered operational thresholds for this project, not universal constants prescribed by benchmarking literature.



### 5.3 Runtime reporting



Quality is the primary objective. Runtime is a practical constraint and a secondary outcome.



Report:



- Final normalized regret at each fixed budget.

- Objective evaluations required to reach each quality target.

- Wall-clock time required to reach each target.

- Percentage of runs reaching each target within the 300-second cap.

- Timeout and failure counts.



Do not combine quality and runtime using an arbitrary weighted score.



## 6. Baselines and Policies



Evaluate the following comparisons:



1. **SBS:** The single solver selected using training families only. Select it by its mean normalized regret on training data; do not assume that the manifest's `de.original` is the SBS.

2. **Random selection:** Randomly select a solver using a reproducible seed.

3. **VBS:** Per-instance oracle selecting the best observed solver result. This is an unattainable reference baseline, not a deployable policy.

4. **Pilot/racing:** Existing pilot-based selection, with all pilot evaluations charged to the total budget.

5. **ELA + simple model:** An offline selection policy using ELA features and a simple model such as k-nearest neighbors or random forest. Training and feature processing must respect the family-level split.

6. **LLM without ELA:** Evaluate only if the existing implementation supports this policy.

7. **LLM with ELA:** Evaluate only if the existing implementation demonstrably uses ELA information. Record its actual implementation and do not infer this capability from its policy name.



If an intended policy cannot be evaluated without changing an existing contract or adding a dependency, stop and ask before making that change.



## 7. SBS, VBS, and Gap Closure



For each held-out instance, compare the selected policy against SBS and VBS.



The primary research metric is:

\[
gap\_closed =
\frac{perf(SBS)-perf(policy)}
     {perf(SBS)-perf(VBS)}
\]
Here, `perf` is normalized regret; lower values are better.



A value of 0 means no improvement over SBS. A value of 1 means the policy matches VBS. Values below 0 indicate performance worse than SBS. Values above 1 are possible and must not be clipped.



If SBS and VBS have equal performance for an instance, the denominator is zero. Flag that case and document its treatment; do not silently assign a gap-closure value.



SBS must be selected using training data only. VBS may use the held-out results only as an oracle reference and must never be used for policy training or selection.



## 8. Performance Matrix



Implement `scripts/run\_performance\_matrix.py`.



For each solver, instance, budget, and seed, execute the solver once and store:



- Instance and family identifiers.

- Solver identifier and configuration.

- Random seed.

- Evaluation budget.

- Best-so-far objective values at convergence checkpoints.

- Final objective value.

- Objective-evaluation count.

- Runtime.

- Completion status and failure details.

- Repository commit hash.

- Relevant environment and hardware information.



Do not rerun the same solver-instance-budget-seed combination separately for each policy.



Selection policies should be evaluated offline by looking up the stored performance traces wherever possible. This keeps comparisons reproducible and avoids unnecessary solver executions.



Only LLM policies require live model calls. Evaluate them on held-out test instances only, cache every response, and record model name/version, temperature, date, and response.



## 9. Policy Evaluation



Implement `scripts/eval\_policies.py`.



The evaluator must:



- Construct family-level training and test folds.

- Select SBS using training data only.

- Train ELA-based models without access to held-out families.

- Evaluate non-LLM policies offline from the performance matrix.

- Account for all policy overhead within the total evaluation budget.

- Preserve and report failed or timed-out runs.

- Produce one summary Markdown table and a machine-readable CSV.



The report must include:



- Mean and median normalized regret.

- Gap closure relative to SBS and VBS.

- Results by problem family.

- Results by dimension and budget.

- Bootstrap confidence intervals.

- Target-reaching rates.

- Runtime and evaluation counts.

- Failure and timeout counts.



Do not drop failed runs when calculating success rates or summarizing policy reliability. Any treatment of missing numerical outcomes must be explicit and consistent across policies.



## 10. Statistical Analysis and Pre-Registered Gates



Use paired comparisons on held-out instance-level results. Report the paired Wilcoxon signed-rank test and bootstrap confidence intervals.



Aggregate seeds within each instance before the primary instance-level paired comparison, and report the aggregation method. Also provide per-family descriptive results.



Because the 36 held-out observations come from only four problem families, the Wilcoxon result must be interpreted cautiously. It does not establish broad generalization to unseen families.



### Gate 1 — Is there a meaningful SBS-to-VBS gap?



On held-out instances, the mean normalized-regret gap between SBS and VBS must be at least 0.10.



If this gate fails, stop and report that the benchmark does not demonstrate a sufficiently large SBS-to-VBS gap for the intended selector evaluation.



### Gate 2 — Does a non-oracle policy close a meaningful part of the gap?



At least one deployable, non-oracle policy must:



- Close at least 30% of the SBS-to-VBS gap on held-out instances.

- Show a statistically significant paired improvement under the pre-registered Wilcoxon test (\\(p < 0.05\\)).

- Have at least 30 valid paired instance-level observations.



If this gate fails, do not claim that SolverScout successfully closes a meaningful portion of the SBS-to-VBS gap.



The statistical limitation caused by having only four problem families must remain explicit even if the numerical sample-size and significance criteria are met.



These gates and thresholds must not be changed after the first experiment begins. Any desired changes must be made and committed before the first run.



## 11. Reproducibility and Reporting



Record the exact repository commit hash used for every experiment.



Preserve raw results, cached LLM responses, configuration snapshots, seeds, runtime measurements, and failure records.



The final report must state:



1. The commit hash.

2. Exact run counts and completed/failed/timed-out counts.

3. Raw output file paths.

4. Results for both quality targets and both budgets.

5. Per-family results.

6. Confidence intervals and statistical test results.

7. Whether each pre-registered gate passed or failed.

8. Any deviations from this protocol and their reasons.



A successful test suite or a successful execution of the harness is not evidence that the scientific research question has been answered.



## 12. Scope Restrictions



This phase is limited to the evaluation harness and the experiments described above.



Do not implement online adaptation, new solver families, exact solvers, reinforcement learning, UI work, new report layers, or new contracts in this phase.



Do not add dependencies or modify architecture, schemas, or existing contracts without stopping and obtaining approval.



If a task falls outside this protocol, record it briefly in `docs/PARKING\_LOT.md` and return to the evaluation harness.



The experiment protocol must be committed before any experimental run begins.

