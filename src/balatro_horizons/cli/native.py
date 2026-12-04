"""Native runtime command."""


def run_native_command(args):
    from balatro_horizons.config import load_config
    from balatro_horizons.game.session import make_bridge

    environment = load_config().environment
    if args.operation == "lock":
        # On Windows the bootstrap script writes the lock.
        if environment.platform != "linux":
            raise ValueError("NATIVE_LOCK_REQUIRES_LINUX")
        return make_bridge(environment).write_lock(args.bundle_sha256)
    bridge = make_bridge(environment)
    if args.operation == "stop":
        bridge.stop()
        return {"stopped": True}
    state = bridge.launch() if args.operation == "launch" else bridge.rpc("bh_inspect")
    return {
        "phase": state["state"],
        "identity": state["bh"]["identity"],
        "ready": state["bh"]["ready"],
        "busy": state["bh"]["busy"],
    }
