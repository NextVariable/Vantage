"""minimal host-neutral CLI.

    sourceglint "recent Japan AI meeting assistant market changes" \\
        [--mode market] [--market jp] [--window 30] [--language en] \\
        [--model FILE_OR_MODULE] [--registry sources.yaml] \\
        [--as-of 2026-09-09T00:00:00Z] [--output brief.md] [--json] [--debug]

Contract:
  * stdout  -> artifact (Markdown brief by default, JSON with --json)
  * stderr  -> warnings / errors (credential-NAME-only, §25 / §55)
  * exit 0  -> SUCCESS / PARTIAL / NO_EVIDENCE (usable result)
  * exit 1  -> invalid request (bad args, clarification required)
  * exit 2  -> pipeline failed / no usable result (or argparse usage error)

Security (§50): the CLI never uses eval/exec/shell; the query is always
passed as data to the canonical ``run_sourceglint`` Python API.
"""
from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from .application.api import run_sourceglint
from .interface.platforms import canonical_platform
from .application.runtime import default_adapter_factory, default_sources
from .host_stdio import StdioHostModel, StdioHostSource
from .ledger import EvidenceLedger
from .interface.request import MODES
from .resources import data_path

EXIT_OK = 0
EXIT_INVALID = 1
EXIT_PIPELINE_FAILED = 2

_MODEL_HELP = (
    "Model injection for offline runs: a .py file exporting build_model() "
    "(no network), or 'module:attribute'. Without a model the semantic "
    "stages cannot run — the core bundles no vendor LLM client."
)


def _build_parser(prog: str = "sourceglint") -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Evidence-linked recent information and demand discovery, with "
            "optional product and GTM decision support."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("query", help="What to research (natural language).")
    p.add_argument("--mode", choices=MODES, default="", help="Engine mode override.")
    p.add_argument("--market", default="", help="Market override (iso code or name).")
    p.add_argument("--window", type=int, default=None, metavar="DAYS",
                   help="Relative window in days (default parse / 30).")
    p.add_argument("--start-date", default="", metavar="YYYY-MM-DD",
                   help="First publication date in a custom UTC window (inclusive).")
    p.add_argument("--end-date", default="", metavar="YYYY-MM-DD",
                   help="Last publication date in a custom UTC window (inclusive).")
    p.add_argument("--max-rounds", type=int, choices=(1, 2, 3), default=None,
                   help="Adaptive research round cap (Vantage 3, legacy adaptive 2).")
    p.add_argument("--research-timeout", type=float, default=90, metavar="SECONDS",
                   help="Discovery deadline for the built-in tools (default 90 seconds).")
    p.add_argument("--language", action="append", default=[], dest="languages",
                   help="Research language (repeatable).")
    p.add_argument("--entity", action="append", default=[], dest="entities",
                   help="Named entity (product/company). Repeatable.")
    p.add_argument("--target", default="", help="Primary entity of interest.")
    p.add_argument("--platform", action="append", default=[], dest="platforms",
                   help="Restrict retrieval to a platform/source name (repeatable). "
                        "Natural language ('only Reddit and GitHub') also works.")
    p.add_argument("--exclude-platform", action="append", default=[], dest="excluded_platforms",
                   help="Exclude a platform/source from this run (repeatable).")
    p.add_argument("--exclude-official", action="store_true",
                   help="Drop owner/vendor-published evidence so only independent observations are analysed.")
    p.add_argument("--baseline", action="store_true",
                   help="Reserved: exits with an error until prior-window retrieval is implemented.")
    p.add_argument("--decision-support", action="store_true",
                   help="Add product/GTM implications and recommendations when requested.")
    p.add_argument("--adaptive", action="store_true",
                   help="Plan research subquestions and allow one bounded follow-up round.")
    opportunity = p.add_mutually_exclusive_group()
    opportunity.add_argument("--opportunities", action="store_true",
                             help="Add evidence-linked opportunity hypotheses when explicitly requested.")
    opportunity.add_argument("--no-opportunities", action="store_true",
                             help="Suppress opportunity analysis, including branded CLI intent detection.")
    p.add_argument("--model", default=None, metavar="FILE|MOD:ATTR", help=_MODEL_HELP)
    p.add_argument("--host-sources-stdio", action="store_true",
                   help="Ask the host agent to handle host_web_search and official_web via JSON lines.")
    p.add_argument("--public-sources-only", action="store_true",
                   help="Use free, public routes without connector credentials or GitHub CLI authentication.")
    p.add_argument("--paid-source-calls", type=int, default=0,
                   help="Explicit maximum metered source HTTP attempts for this run (default: 0).")
    p.add_argument("--registry", default=None, metavar="YAML",
                   help="source registry YAML (default config/sources.yaml).")
    p.add_argument("--as-of", default=None, metavar="ISO",
                   help="Deterministic 'as of' timestamp (ISO 8601).")
    p.add_argument("--output", default=None, metavar="FILE",
                   help="Write the brief markdown to FILE (stdout otherwise).")
    p.add_argument("--ledger", default=None, metavar="JSONL",
                   help="Persist retained evidence to a fresh JSONL path for reuse.")
    p.add_argument("--json", action="store_true", help="Emit SkillResult JSON.")
    p.add_argument("--debug", action="store_true",
                   help="Print stage statuses + warnings to stderr.")
    return p


def _load_registry(path: str | None) -> list[dict[str, Any]] | None:
    """Registry payload from --registry, or None => api default."""
    if not path:
        return None
    import yaml

    p = Path(path)
    if not p.exists() and p.parts and p.parts[0] == "config":
        p = data_path(*p.parts)
    if not p.exists():
        raise ValueError(f"--registry file not found: {path}")
    data = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"--registry must contain a list of source entries: {path}")
    return data


def _load_model(spec: str | None) -> Any:
    """Resolve the injected model from a .py file or 'module:attribute'.

    File form: the file must define ``build_model()`` returning a model
    instance. Module form: ``package.module:attribute``.
    """
    if not spec:
        return None
    if ":" in spec and not spec.endswith(".py"):
        module_name, _, attr = spec.partition(":")
        module = importlib.import_module(module_name)
        factory = getattr(module, attr)
        if callable(factory):
            return factory()
        return factory
    path = Path(spec)
    if not path.exists() or path.suffix != ".py":
        raise ValueError(
            f"--model must be a .py file defining build_model() or "
            f"'module:attribute'; got {spec!r}"
        )
    module_name = f"_gtm_cli_model_{abs(hash(str(path.resolve()))) % (10 ** 8)}"
    spec_obj = importlib.util.spec_from_file_location(module_name, str(path.resolve()))
    if spec_obj is None or spec_obj.loader is None:
        raise ValueError(f"cannot load model file: {path}")
    module = importlib.util.module_from_spec(spec_obj)
    spec_obj.loader.exec_module(module)
    factory = getattr(module, "build_model", None)
    if not callable(factory):
        raise ValueError(f"model file must define build_model(): {path}")
    return factory()


def _emit(result: Any, args: argparse.Namespace, stream: Any) -> None:
    """Write the artifact to stdout or --output; warnings to stderr."""
    if args.output:
        Path(args.output).write_text(result.brief_markdown, encoding="utf-8")
        print(f"brief written to {args.output}", file=sys.stderr)
    elif args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(result.brief_markdown)


def _main(argv: Sequence[str] | None, *, branded: bool) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] == "doctor":
        from .health import main as doctor
        return doctor(arguments[1:])
    if arguments and arguments[0] == "setup":
        from .setup_wizard import run_setup
        return run_setup(arguments[1:])
    parser = _build_parser("vantage" if branded else "sourceglint")
    args = parser.parse_args(argv)
    from .interface.parser import requests_opportunities

    try:
        if args.paid_source_calls < 0 or (args.public_sources_only and args.paid_source_calls):
            raise ValueError("paid source attempts require an explicit nonnegative budget outside public-only mode")
        sources = _load_registry(args.registry)
        model = _load_model(args.model)
        # The legacy launcher keeps its established interactive frame order.
        if isinstance(model, StdioHostModel):
            model.host_led = branded and args.host_sources_stdio
        if args.public_sources_only:
            sources = [
                row for row in (sources if sources is not None else default_sources())
                if row.get("cost") == "free" and not row.get("auth_required")
            ]
        adapter_factory = None
        if args.host_sources_stdio or args.public_sources_only:
            def adapter_factory(name, plan):
                if args.host_sources_stdio and name in ("host_web_search", "official_web"):
                    return StdioHostSource(name)
                if args.public_sources_only:
                    return default_adapter_factory(name, plan, allow_credentials=False)
                return default_adapter_factory(name, plan)
        ledger = None
        if args.ledger:
            ledger_path = Path(args.ledger)
            if ledger_path.exists() and ledger_path.stat().st_size:
                raise ValueError("--ledger must be empty or new; choose a fresh path for this research run")
            ledger = EvidenceLedger(ledger_path)
        result = run_sourceglint(
            args.query,
            mode=args.mode,
            market=args.market,
            window_days=args.window,
            start_date=args.start_date,
            end_date=args.end_date,
            languages=tuple(args.languages),
            entities=tuple(args.entities),
            target=args.target,
            source_preferences=tuple(canonical_platform(p) for p in args.platforms),
            platform_scope=bool(args.platforms),
            excluded_sources=tuple(canonical_platform(p) for p in args.excluded_platforms),
            exclude_official=args.exclude_official,
            baseline=args.baseline,
            decision_support=args.decision_support,
            adaptive=branded or args.adaptive,
            research_rounds=args.max_rounds or (3 if branded else 2),
            research_timeout_seconds=args.research_timeout,
            paid_source_calls=args.paid_source_calls,
            opportunities=args.opportunities or (branded and not args.no_opportunities and requests_opportunities(args.query)),
            model=model,
            adapter_factory=adapter_factory,
            sources=sources,
            ledger=ledger,
            raw_output=str(Path(args.ledger).with_suffix(".raw.jsonl")) if args.ledger else None,
            as_of=args.as_of or datetime.now(timezone.utc),
        )
    except ValueError as exc:
        # Invalid request / bad model spec — user fixable.
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_INVALID
    except Exception as exc:  # pragma: no cover - defensive terminal failure
        print(f"pipeline error: {exc}", file=sys.stderr)
        if args.debug:
            import traceback

            traceback.print_exc(file=sys.stderr)
        return EXIT_PIPELINE_FAILED

    if args.debug:
        print("stage statuses:", dict(result.stage_statuses), file=sys.stderr)
        for w in result.warnings:
            print(f"warning: {w}", file=sys.stderr)

    if result.request is not None and result.request.needs_clarification:
        print(
            f"clarification required: {result.warnings[0] if result.warnings else ''}",
            file=sys.stderr,
        )
        return EXIT_INVALID

    if result.status.value == "FAILED":
        print("no usable result.", file=sys.stderr)
        for w in result.warnings:
            print(f"warning: {w}", file=sys.stderr)
        if result.brief_markdown:
            _emit(result, args, sys.stdout)
        return EXIT_PIPELINE_FAILED

    if result.status.value == "NO_EVIDENCE":
        print(
            "note: no usable evidence was retrieved for this research request.",
            file=sys.stderr,
        )

    _emit(result, args, sys.stdout)
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    return _main(argv, branded=False)


def vantage_main(argv: Sequence[str] | None = None) -> int:
    return _main(argv, branded=True)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
