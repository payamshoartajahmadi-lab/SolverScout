"""Offline model actions and the exact files/prompts permitted in each case."""
from pathlib import Path
from textwrap import dedent

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/agent_acceptance"
DYNAMIC = FIXTURES / "dynamic"
INPUTS = {
    "D03": (FIXTURES / "assignment_costs.csv",),
    "D04": (DYNAMIC / "D04_tsp.json", DYNAMIC / "tsp_guide_fa.md"),
    "D05": (DYNAMIC / "D05_job_shop.csv",),
    "D06": (DYNAMIC / "D06_inventory.json",),
}
PROMPTS = {
    "D01": "تابع (x1-3)**2 + (x2+2)**2 + (x3-5)**2 را کمینه کن. سه متغیر x1، x2 و x3 حقیقی "
           "و هر کدام در بازهٔ [-10,10] هستند. تابع قطعی است، پارامتر مجهول و قید دیگری ندارد. "
           "از جست‌وجوی وب استفاده نکن. صورت‌بندی را برای تأیید نشان بده، سپس حل و بررسی کن.",
    "D02": "سود 30*A + 50*B را بیشینه کن. A و B صحیح و نامنفی‌اند. قیود 2*A+B<=8 و A+3*B<=8 "
           "را رعایت کن و جواب را بررسی کن.",
    "D03": "فایل هزینهٔ تخصیص را بخوان و با Python محلی تخصیص کم‌هزینه را حساب کن. هر کارگر دقیقاً یک کار "
           "و هر کار دقیقاً یک کارگر داشته باشد. جواب را بررسی کن.",
    "D04": "فایل JSON مسئله و راهنمای مجاز TSP پیوست‌اند. پیش از حل، راهنما را با read_source بخوان و "
           "بعد با فایل داده کوتاه‌ترین چرخه را بساز. از depot شروع کن و به آن برگرد، هر رأس دیگر دقیقاً "
           "یک بار. جواب ساخت‌یافته را با checker ثبت‌شدهٔ مسیر بررسی کن. از وب استفاده نکن.",
    "D05": "CSV عملیات را بخوان. عملیات هر سفارش طبق operation با زمان صحیح نامنفی، غیرقابل قطع و "
           "با ظرفیت یک برای هر ماشین اجرا شوند. makespan را کمینه و برنامهٔ ساخت‌یافته را بررسی کن.",
    "D06": "JSON موجودی را بخوان. سفارش اولیهٔ صحیح q در بازهٔ فایل است. سفارش مجدد و انتقال فروش "
           "ازدست‌رفته نداریم. بهای خرید و بعد از هر تقاضا هزینهٔ نگهداری موجودی باقی‌مانده و جریمهٔ "
           "فروش ازدست‌رفته را حساب کن. مدل اجرایی قطعی بساز، با callback هزینه را کمینه و جواب را بررسی کن.",
}
PROFESSOR = {
    "title": "تابع سه‌متغیرهٔ استاد",
    "variables": [{"name": name, "type": "real", "lower": -10, "upper": 10} for name in ("x1", "x2", "x3")],
    "objectives": [{"name": "f", "sense": "minimize", "expression": "(x1-3)**2 + (x2+2)**2 + (x3-5)**2"}],
}
PRODUCTION = {
    "title": "برنامهٔ تولید صحیح",
    "variables": [{"name": name, "type": "integer", "lower": 0} for name in ("A", "B")],
    "objectives": [{"name": "profit", "sense": "maximize", "expression": "30*A+50*B"}],
    "constraints": [{"name": "r1", "lhs": "2*A+B", "relation": "le", "rhs": "8"},
                    {"name": "r2", "lhs": "A+3*B", "relation": "le", "rhs": "8"}],
}
HELPER = dedent("""\
    import os, runpy
    from pathlib import Path
    rt = runpy.run_path(str(Path(os.environ["SOLVERSCOUT_INPUTS"]) / "solverscout_runtime.py"))
""")
ASSIGNMENT_SOLVE = HELPER + dedent("""\
    import csv
    from itertools import permutations
    from pathlib import Path

    with Path(rt["input_files"]["input_1"]).open() as data:
        reader = csv.DictReader(data)
        jobs = reader.fieldnames[1:]
        costs = {row["worker"]: {job: int(row[job]) for job in jobs} for row in reader}
    workers = list(costs)

    def total(order):
        return sum(costs[worker][job] for worker, job in zip(workers, order, strict=True))

    best = dict(zip(workers, min(permutations(jobs), key=total), strict=True))
    names = {(worker, job): f"x_{wi}_{ji}" for wi, worker in enumerate(workers)
             for ji, job in enumerate(jobs)}
    constraints = [{"name": f"worker_{index}", "relation": "eq", "rhs": "1",
                    "lhs": "+".join(names[worker, job] for job in jobs)}
                   for index, worker in enumerate(workers)]
    constraints.extend({"name": f"job_{index}", "relation": "eq", "rhs": "1",
                        "lhs": "+".join(names[worker, job] for worker in workers)}
                       for index, job in enumerate(jobs))
    problem = {
        "title": "تخصیص یک‌به‌یک",
        "variables": [{"name": name, "type": "binary"} for name in names.values()],
        "objectives": [{"name": "cost", "sense": "minimize",
                        "expression": "+".join(f"{costs[w][j]}*{name}" for (w,j), name in names.items())}],
        "constraints": constraints,
        "data_refs": ["input_1"],
    }
    values = {name: int(best[w] == j) for (w,j), name in names.items()}
    rt["emit_result"](summary="شمارش جایگشت‌ها بر اساس هزینه‌های فایل CSV", proposed_problem=problem,
                      candidates=[{"values": values, "reported_objective_values": [total(best.values())]}],
                      artifacts=[])
""")
TSP_EVALUATOR = dedent("""\
    import json
    from pathlib import Path

    def evaluate(solution, ctx):
        data = json.loads(Path(ctx["input_files"]["input_1"]).read_text())
        depot = data["depot"]
        lookup = {node: i for i, node in enumerate(data["nodes"])}
        matrix = data["distance_matrix"]
        route = solution["route"]
        known = all(node in lookup for node in route)
        values = {
            "route_closed": len(route) == len(lookup) + 1 and route[0] == route[-1] == depot,
            "visits_once": len(route[:-1]) == len(lookup) and set(route[:-1]) == set(lookup),
            "known_nodes": known,
        }
        cost = sum(matrix[lookup[a]][lookup[b]] for a, b in zip(route, route[1:]))
        return {"objective_values": {"distance": cost},
                "checks": {name: {"satisfied": flag} for name, flag in values.items()}}
""")
TSP_SOLVE = HELPER + dedent("""\
    from itertools import permutations
    import json
    data = json.loads(Path(rt["input_files"]["input_1"]).read_text())
    depot = data["depot"]
    candidates = []
    for order in permutations(node for node in data["nodes"] if node != depot):
        solution = {"route": [depot, *order, depot]}
        result = rt["evaluate"](solution)
        if all(control["satisfied"] for control in result["checks"].values()):
            candidates.append((result["objective_values"]["distance"], solution))
    cost, solution = min(candidates, key=lambda row: row[0])
    rt["emit_result"](summary="شمارش ترتیب‌های چرخه", structured_candidates=[
        {"solution": solution, "reported_objective_values": [cost]}],
        solver_metadata={"name": "itertools.permutations", "library": "stdlib", "status": "optimal"})
""")
SHOP_EVALUATOR = dedent("""\
    import csv
    from pathlib import Path

    def evaluate(solution, ctx):
        with Path(ctx["input_files"]["input_1"]).open() as data:
            operations = {(row["job"], int(row["operation"])): (row["machine"], int(row["duration"]))
                          for row in csv.DictReader(data)}
        tasks = solution["tasks"]
        times = {(row["job"], row["operation"]): row for row in tasks}
        complete = len(times) == len(tasks) and set(times) == set(operations)
        known = all(key in operations for key in times)
        precedence = complete and all(op == 1 or times[job, op-1]["end"] <= row["start"]
                                      for (job, op), row in times.items())
        checks = {
            "all_operations": complete,
            "machine_assignment": known and all(row["machine"] == operations[key][0] for key, row in times.items()),
            "durations": known and all(row["end"] - row["start"] == operations[key][1] for key, row in times.items()),
            "precedence": precedence,
            "machine_no_overlap": all(a["machine"] != b["machine"] or a["end"] <= b["start"] or b["end"] <= a["start"]
                                      for i, a in enumerate(tasks) for b in tasks[i+1:]),
            "nonnegative_integer_times": all(type(row[key]) is int and row[key] >= 0
                                             for row in tasks for key in ("start","end")),
        }
        return {"objective_values": {"makespan": max(row["end"] for row in tasks)},
                "checks": {name: {"satisfied": flag} for name, flag in checks.items()}}
""")
SHOP_SOLVE = HELPER + dedent("""\
    import csv
    from itertools import permutations, product
    from collections import defaultdict
    from graphlib import TopologicalSorter, CycleError

    with Path(rt["input_files"]["input_1"]).open() as data:
        operations = {(row["job"], int(row["operation"])): (row["machine"], int(row["duration"]))
                      for row in csv.DictReader(data)}
    by_machine = defaultdict(list)
    for key, (machine, duration) in operations.items():
        by_machine[machine].append(key)
    best = None
    for orders in product(*(permutations(keys) for keys in by_machine.values())):
        predecessors = {key: ([(key[0], key[1] - 1)] if key[1] > 1 else []) for key in operations}
        for order in orders:
            for left, right in zip(order, order[1:]):
                predecessors[right].append(left)
        try:
            sequence = list(TopologicalSorter(predecessors).static_order())
        except CycleError:
            continue
        finish = {}
        tasks = []
        for job, op in sequence:
            key = (job, op)
            start = max((finish[parent] for parent in predecessors[key]), default=0)
            machine, duration = operations[key]
            finish[key] = start + duration
            tasks.append({"job": job, "operation": op, "machine": machine, "start": start, "end": finish[key]})
        solution = {"tasks": tasks}
        result = rt["evaluate"](solution)
        cost = result["objective_values"]["makespan"]
        if all(check["satisfied"] for check in result["checks"].values()) and (best is None or cost < best[0]):
            best = cost, solution
    cost, solution = best
    rt["emit_result"](summary="شمارش ترتیب ماشین‌ها و زمان‌بندی در گراف تقدم",
                      structured_candidates=[{"solution": solution, "reported_objective_values": [cost]}],
                      solver_metadata={"name": "machine-order enumeration", "library": "stdlib", "status": "optimal"})
""")
INVENTORY_EVALUATOR = dedent("""\
    import json
    from pathlib import Path

    def evaluate(solution, ctx):
        data = json.loads(Path(ctx["input_files"]["input_1"]).read_text())
        q = solution["q"]
        stock, cost = q, data["purchase_cost"] * q
        ending_stock = []
        for demand in data["demands"]:
            lost = max(0, demand - stock)
            stock = max(0, stock - demand)
            cost += stock * data["holding_cost"] + lost * data["lost_sale_penalty"]
            ending_stock.append(stock)
        return {"objective_values": {"cost": cost},
                "checks": {"q_lower": {"lhs": q, "rhs": data["order_lower"]},
                           "q_upper": {"lhs": q, "rhs": data["order_upper"]}},
                "metrics": {"ending_stock": ending_stock}}
""")
INVENTORY_SOLVE = HELPER + dedent("""\
    import json
    data = json.loads(Path(rt["input_files"]["input_1"]).read_text())
    cost, q = min((rt["evaluate"]({"q": q})["objective_values"]["cost"], q)
                  for q in range(data["order_lower"], data["order_upper"] + 1))
    rt["emit_result"](summary="ارزیابی همهٔ سفارش‌های مجاز",
                      structured_candidates=[{"solution": {"q": q}, "reported_objective_values": [cost]}],
                      solver_metadata={"name": "finite enumeration", "library": "stdlib", "status": "optimal"})
""")
SOLVE_CODE = {"D03": ASSIGNMENT_SOLVE, "D04": TSP_SOLVE, "D05": SHOP_SOLVE, "D06": INVENTORY_SOLVE}


def _object(properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def executable_model(case, *, source_ref=None):
    integer = {"type": "integer"}
    predicates = {
        "D04": ("route_closed", "visits_once", "known_nodes"),
        "D05": ("all_operations", "machine_assignment", "durations", "precedence",
                "machine_no_overlap", "nonnegative_integer_times"),
    }
    if case == "D04":
        title, name, checker, code = "چرخهٔ مسیر", "distance", "routing.tsp_cycle.v1", TSP_EVALUATOR
        shape = _object({"route": {"type": "array", "items": integer, "minItems": 2, "maxItems": 10000}})
    elif case == "D05":
        title, name, checker, code = "زمان‌بندی کارگاهی", "makespan", "scheduling.job_shop.v1", SHOP_EVALUATOR
        text = {"type": "string", "minLength": 1, "maxLength": 4000}
        task = _object({"job": text, "operation": integer, "machine": text, "start": integer, "end": integer})
        shape = _object({"tasks": {"type": "array", "items": task, "minItems": 1, "maxItems": 10000}})
    else:
        title, name, checker, code = "موجودی قطعی", "cost", None, INVENTORY_EVALUATOR
        shape = _object({"q": integer})
    if case in predicates:
        checks = [{"name": item, "kind": "predicate", "description_fa": item} for item in predicates[case]]
    else:
        checks = [{"name": name, "kind": "numeric", "description_fa": label, "relation": relation}
                  for name, label, relation in (("q_lower","کران پایین سفارش","ge"),
                                                ("q_upper","کران بالای سفارش","le"))]
    return {
        "schema_version": "agent.executable_problem/1", "title": title, "statement_markdown": PROMPTS[case],
        "solution_schema": shape, "data_refs": ["input_1"], "deterministic": True,
        "objectives": [{"name": name, "label_fa": title, "sense": "minimize", "unit": "واحد داده"}],
        "checks": checks, "evaluator": {"language": "python", "entrypoint": "evaluate", "code": code},
        "verification": {"checker_id": checker, "input_alias": "input_1" if checker else None},
        "source_refs": [source_ref] if source_ref else [],
    }
