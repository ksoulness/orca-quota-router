#!/usr/bin/env python3
"""Inspect and edit non-secret quota-router DIY settings."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from quota_router import CONFIG_PATH, load_config


def save_config(config: dict[str, Any], path: Path) -> None:
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Configure quota-router DIY thresholds and layer models.")
    parser.add_argument("--config", default=str(CONFIG_PATH))
    subparsers = parser.add_subparsers(dest="command", required=True)

    show = subparsers.add_parser("show")
    show.add_argument("--json", action="store_true")

    set_quota = subparsers.add_parser("set-quota")
    set_quota.add_argument("--neon-20x-weekly", type=float)
    set_quota.add_argument("--gpt-pro-weekly", type=float)

    set_layer = subparsers.add_parser("set-layer")
    set_layer.add_argument("layer", choices=("router", "analysis", "execution"))
    set_layer.add_argument("--choice", choices=("auto", "sol", "neon", "dsh", "lite", "free", "helium"))
    set_layer.add_argument(
        "--set-default-choice",
        choices=("auto", "sol", "neon", "dsh", "lite", "free", "helium"),
        help="Explicitly set diy.layers.<layer>.default_choice without tying it to --choice.",
    )
    set_layer.add_argument(
        "--redirect-dsh-to-helium",
        choices=("true", "false"),
        help="Set execution_routing.redirect_dsh_to_helium.",
    )
    set_layer.add_argument("--agent")
    set_layer.add_argument("--model")
    set_layer.add_argument("--display")
    set_layer.add_argument("--effort")

    args = parser.parse_args()
    path = Path(args.config)
    config = load_config(path)

    if args.command == "show":
        payload = config.get("diy", {})
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    diy = config.setdefault("diy", {})
    quota = diy.setdefault("quota_fields", {})
    policy = config.setdefault("routing_policy", {})
    quota_updates = {
        "neon_20x_weekly_min_remaining_percent": getattr(args, "neon_20x_weekly", None),
        "gpt_pro_weekly_min_remaining_percent": getattr(args, "gpt_pro_weekly", None),
    }
    policy_keys = {
        "neon_20x_weekly_min_remaining_percent": "neon_main_weekly_min_remaining_percent",
        "gpt_pro_weekly_min_remaining_percent": "sol_weekly_min_remaining_percent",
    }

    if args.command == "set-quota":
        for key, value in quota_updates.items():
            if value is None:
                continue
            if not 0 <= value <= 100:
                raise SystemExit(f"{key} must be between 0 and 100")
            quota[key] = value
            policy[policy_keys[key]] = value
    else:
        layers = diy.setdefault("layers", {})
        layer = layers.setdefault(args.layer, {})
        if args.set_default_choice is not None:
            layer["default_choice"] = args.set_default_choice
        if args.redirect_dsh_to_helium is not None:
            exec_routing = config.setdefault("execution_routing", {})
            exec_routing["redirect_dsh_to_helium"] = args.redirect_dsh_to_helium == "true"
        if args.choice is not None:
            if args.set_default_choice is None:
                layer["default_choice"] = args.choice
            choices = layer.get("choices")
            if isinstance(choices, dict) and args.choice in choices:
                layer = choices[args.choice]
            elif args.layer == "analysis" and args.choice in ("sol", "neon"):
                layer = layer.setdefault("choices", {}).setdefault(args.choice, {})
        for key in ("agent", "model", "display", "effort"):
            value = getattr(args, key)
            if value:
                layer[key] = value

    save_config(config, path)
    print(json.dumps(config["diy"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
