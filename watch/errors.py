"""Shared sanitized errors for media service and season requests."""


class PreloadError(Exception):
        """A media service refused or failed a call."""


class PreloadRefusedError(PreloadError):
        """The media service answered with a problem and said why.

        The message is the service's own text, e.g. "nothing to cache for a
        series with those options", so it belongs in the reply to the person
        who asked rather than in a generic failure.
        """


class SeasonError(ValueError):
        """A season change cannot proceed under the selected retention plan."""
