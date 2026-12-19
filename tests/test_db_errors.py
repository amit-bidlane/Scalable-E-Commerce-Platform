"""The app's engine leaves the parameter list out of database errors."""

import traceback
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from app.db.session import engine


async def test_the_parameter_list_is_left_out_of_a_database_error() -> None:
    """hide_parameters removes SQLAlchemy's [parameters: ...] part. Values that the database or the driver put
    in their own messages (for example the DETAIL line of a unique violation) are not covered."""
    value = f"bound-{uuid.uuid4().hex}"  # built at run time, so no source line in a traceback holds it
    try:
        with pytest.raises(ProgrammingError) as caught:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT * FROM no_such_table WHERE name = :v"), {"v": value})
    finally:
        await engine.dispose()  # the app's pool must not outlive this test's event loop

    message = str(caught.value)
    assert "no_such_table" in message
    assert value not in message
    assert value not in "".join(traceback.format_exception(caught.value))
