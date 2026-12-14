"""The CRS error, apart from crs_functions so geode objects can raise it without import cycle."""


class CrsError(Exception):
    """A CRS request the data cannot follow: reported to the user, the data is unchanged."""
