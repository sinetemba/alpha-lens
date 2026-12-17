from sqlalchemy import Column, Integer, DateTime, Text
from .base import Base


class PennyScanSnapshot(Base):
    """Latest penny-stock scan result, shared between writers and readers.

    The updater's daily near-low job writes it (and the page's Rescan), so
    the Penny Stocks page can serve it instead of re-paying a ~120-symbol
    Yahoo download on every visit. One row (id=1), the whole scan as JSON -
    the result is only ever read whole, so a normalized schema would buy
    nothing.
    """

    __tablename__ = "penny_scan_snapshot"

    id = Column(Integer, primary_key=True)
    scanned_at = Column(DateTime, nullable=False)  # naive UTC
    payload = Column(Text, nullable=False)         # {"results": [...], "missing": [...]}

    def __repr__(self):
        return f"<PennyScanSnapshot(scanned_at={self.scanned_at})>"
