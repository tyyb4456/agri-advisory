# app/models/__init__.py

from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

# The same names Postgres gives constraints by default, so the names in the
# models match the existing database and every constraint can be dropped by name.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "%(table_name)s_%(column_0_name)s_key",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "%(table_name)s_%(column_0_name)s_fkey",
    "pk": "%(table_name)s_pkey",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


# Import order matters — Farmer must come before Field and AdvisoryRequest
# because they hold the ForeignKey references.
from .farmer import Farmer          # noqa: E402, F401
from .field import Field            # noqa: E402, F401
from .advisory import AdvisoryRequest  # noqa: E402, F401
from .detection import Detection    # noqa: E402, F401
from .user import User              # noqa: E402, F401
from .whatsapp_message import WhatsAppMessage  # noqa: E402, F401
from .agent_run import AgentRun     # noqa: E402, F401
from .contact import Contact        # noqa: E402, F401
from .escalation import Escalation  # noqa: E402, F401
from .treatment import Treatment    # noqa: E402, F401
