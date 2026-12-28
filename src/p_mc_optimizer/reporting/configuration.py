"""Configuration provenance from durable requests, without consulting the live catalog."""


def catalog_execution_configuration(row):
    request = (row or {}).get("request") or {}
    if request.get("schema_version") not in {"2.0", "2.1"}:
        return {}
    numeric = request.get("numeric_execution")
    parameters = request.get("configuration_snapshot")
    effective = parameters if numeric is None else {
        item["name"]: item["value"] for item in numeric["effective_configuration"]["parameters"]
    }
    return {
        "implementation_id": request["implementation_id"],
        "config_id": request["config_id"],
        "catalog_hash": request["catalog_hash"],
        "parameters": parameters,
        "effective_config_hash": numeric["effective_config_hash"] if numeric else request["config_hash"],
        "effective_parameters": effective,
        "phase": row["phase"],
        "execution_id": row["execution_id"],
        "trial_id": row["trial_id"],
    }


def selected_catalog_configuration(decision, rows):
    if not decision or not (decision.get("selected_algorithm_id") and decision.get("selected_config_id")):
        return None
    pair = (decision["selected_algorithm_id"], decision["selected_config_id"])
    for row in rows:
        request = row.get("request") or {}
        if row["phase"] == "main" and (request.get("implementation_id"), request.get("config_id")) == pair:
            recorded = catalog_execution_configuration(row)
            if recorded:
                return recorded
    return {"implementation_id": pair[0], "config_id": pair[1]}
