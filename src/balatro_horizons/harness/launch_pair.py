"""A launch's deck and stake, checked against the run's effective config before play.

`bh run --deck --stake` applies the pair to its own copy of the config. The pair it was
given is the expected value: the config the game is built from must hold it, checked at the
first private observation, before the agent sees the game or any model request, token
counts included, is made. A pair lost on the way stops the episode with its own code, and
`bh run` exits with that code's own status, so the worker can name it. The native start
check, which compares the engine's pair with the config's, is separate and stays: both can
agree on a pair that isn't the launch's.
"""

CONFIGURATION_NOT_APPLIED = "CONFIGURATION_NOT_APPLIED"
# After the seeded guards' 80 and 81.
EXIT_CODES = {CONFIGURATION_NOT_APPLIED: 82}


class ConfigurationStop(Exception):
    """The episode stops before play on a pair that isn't the launch's."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def config_pair(config):
    return {"deck": config.environment.deck, "stake": config.environment.stake}


class PairedGame:
    """The game, with the launch's pair checked against its config's at its first
    observation. Everything else passes through."""

    def __init__(self, game, expected, effective):
        self._game = game
        self._expected = expected
        self._effective = effective
        self._checked = False

    def __getattr__(self, name):
        return getattr(self._game, name)

    def observe_private(self):
        if not self._checked:
            if self._effective != self._expected:
                raise ConfigurationStop(CONFIGURATION_NOT_APPLIED)
            self._checked = True
        return self._game.observe_private()
