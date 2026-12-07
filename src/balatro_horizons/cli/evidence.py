"""Evidence command family over package-owned orchestration."""

import json
import subprocess
import sys


def run_evidence_command(args):
    operation = args.evidence_operation
    if operation == "plan":
        from balatro_horizons.evidence.stages import plan

        return plan(
            gameplay_only=args.gameplay_only,
            connection_only=args.connection_only,
            continuation_only=args.continuation_only,
            interruption_only=args.interruption_only,
            session_expiry_only=args.session_expiry_only,
            configurations_only=args.configurations_only,
            resume_actions=getattr(args, "resume_actions", False),
            resume_certification=getattr(args, "resume_certification", False),
            platform=getattr(args, "platform", "windows"),
        )
    if operation == "collect":
        if args.configurations_only:
            return collect_configurations(args)
        if args.baseline_root is not None or args.offline_report is not None:
            raise ValueError("BASELINE_AND_OFFLINE_REPORT_REQUIRE_CONFIGURATIONS_ONLY")
        if args.session_expiry_only:
            return collect_session_expiry(args)
        if args.fixture_report is not None:
            raise ValueError("FIXTURE_REPORT_REQUIRES_SESSION_EXPIRY_ONLY")
        if args.interruption_only:
            return collect_interruption(args)
        if args.continuation_only:
            return collect_continuation(args)
        if args.report is not None:
            raise ValueError("REPORT_REQUIRES_CONTINUATION_ONLY")
        from balatro_horizons.evidence.collect.orchestrator import collect

        return collect(
            from_stage=args.from_stage,
            gameplay_only=args.gameplay_only,
            action_episode_id=args.episode_id,
        )
    if operation == "certify":
        from balatro_horizons.evidence.release import certify_release

        return certify_release()
    if operation == "publish":
        from balatro_horizons.evidence.publish import publish

        return publish()
    if operation == "reuse":
        return reuse_evidence(args)
    if operation == "configurations":
        from balatro_horizons.evidence.configurations import accept

        return accept(args.root, args.baseline, args.report, args.offline_report, apply=args.apply)
    from balatro_horizons.evidence.inspect import inspect_artifact

    return inspect_artifact(args.artifact, args.limit)


def windows_only(config):
    """The diagnostics need the Windows interop session or the bridge script, so on a Linux
    environment each one refuses before any launch."""
    if config.environment.platform == "linux":
        raise ValueError("DIAGNOSTIC_WINDOWS_ONLY")
    return config


def collect_configurations(args):
    from balatro_horizons.config import ROOT, load_config
    from balatro_horizons.evidence.collect.configurations import collect

    if (not args.report or not args.baseline_root or not args.offline_report
            or args.from_stage or args.episode_id or args.fixture_report or args.gameplay_only
            or args.continuation_only or args.interruption_only or args.session_expiry_only):
        raise ValueError("CONFIGURATION_COLLECTION_REQUIRES_BASELINE_REPORT_AND_OFFLINE_ONLY")
    result = collect(windows_only(load_config(ROOT / "configs/pilot.yaml")), args.baseline_root,
                     args.offline_report, args.report,
                     on_progress=lambda completed, total: print(
                         json.dumps({"configurations_checked": completed, "total": total}),
                         file=sys.stderr, flush=True,
                     ))
    if result["status"] != "passed":
        raise ValueError(result["reason"])
    return result


def collect_session_expiry(args):
    from balatro_horizons.config import ROOT, load_config
    from balatro_horizons.evidence.collect.session_expiry import collect

    if (args.report is None or args.fixture_report is None or args.from_stage or args.episode_id
            or args.gameplay_only or args.continuation_only or args.interruption_only):
        raise ValueError("SESSION_EXPIRY_REQUIRES_TWO_REPORTS_AND_NO_OTHER_MODE")
    config = windows_only(load_config(ROOT / "configs/smoke.yaml"))
    result = collect(config, args.report, args.fixture_report)
    if result["status"] != "passed":
        raise ValueError(result["reason"])
    return result


def collect_continuation(args):
    from balatro_horizons.config import ROOT, load_config
    from balatro_horizons.evidence.collect.continuation import collect

    if args.report is None or args.from_stage or args.episode_id or args.gameplay_only:
        raise ValueError("CONTINUATION_REQUIRES_REPORT_AND_NO_RESUME_MODE")
    result = collect(windows_only(load_config(ROOT / "configs/smoke.yaml")), args.report)
    if result["status"] != "passed":
        raise ValueError(result["reason"])
    return result


def collect_interruption(args):
    from balatro_horizons.config import ROOT, load_config
    from balatro_horizons.evidence.collect.interruption import collect

    if args.report is None or args.from_stage or args.episode_id or args.gameplay_only or args.continuation_only:
        raise ValueError("INTERRUPTION_REQUIRES_REPORT_AND_NO_RESUME_MODE")
    result = collect(windows_only(load_config(ROOT / "configs/smoke.yaml")), args.report)
    if result["status"] != "passed":
        raise ValueError(result["reason"])
    return result


def reuse_evidence(args):
    from balatro_horizons.evidence.reuse import activate, prepare

    try:
        certificate, evidence = prepare(
            args.root,
            args.candidate,
            args.baseline,
            args.offline_report,
        )
    except subprocess.CalledProcessError as error:
        raise ValueError("EVIDENCE_REUSE_GIT_FAILED") from error
    if args.apply:
        activate(args.root, args.candidate, certificate, evidence)
    return {
        "compatible": True,
        "activated": args.apply,
        "accepted_implementation_hash": certificate["accepted_implementation_hash"],
        "native_implementation_hash": certificate["native_implementation_hash"],
        "reused_certificate": certificate["reuse"]["parent_certificate_id"],
        "native_launches": 0,
        "checkpoint_certificates_migrated": False,
    }
