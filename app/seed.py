"""Demo catalogue so the web UI has something to book on first start."""

import string
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Movie, Screen, Seat, Show, ShowSeat

MOVIES = [
    ("Inception", 148),
    ("Interstellar", 169),
    ("The Grand Budapest Hotel", 99),
    ("Spirited Away", 125),
]
SCREENS = [("Screen 1", 8, 12), ("Screen 2", 6, 10)]  # name, rows, seats per row
SHOW_HOURS = [(1, 8), (1, 13), (2, 10), (2, 14)]  # (days from today, hour UTC) - daytime/evening in EU & Asia


async def seed_demo_data(session: AsyncSession) -> bool:
    """Insert demo data once (only if there are no upcoming shows). Returns True if seeded."""
    async with session.begin():
        # Several API workers boot at once - only one of them may seed.
        await session.execute(text("SELECT pg_advisory_xact_lock(727275)"))
        now = datetime.now(timezone.utc)
        upcoming = await session.scalar(select(func.count()).select_from(Show).where(Show.starts_at > now))
        if upcoming:
            return False

        movies = []
        for title, minutes in MOVIES:
            movie = await session.scalar(select(Movie).where(Movie.title == title))
            if movie is None:
                movie = Movie(title=title, duration_minutes=minutes)
                session.add(movie)
            movies.append(movie)

        screens = []
        for name, rows, per_row in SCREENS:
            screen = await session.scalar(select(Screen).where(Screen.name == name))
            if screen is None:
                screen = Screen(name=name)
                session.add(screen)
                await session.flush()
                await session.execute(
                    insert(Seat),
                    [
                        {"screen_id": screen.id, "row_label": string.ascii_uppercase[r], "number": n}
                        for r in range(rows)
                        for n in range(1, per_row + 1)
                    ],
                )
            screens.append(screen)
        await session.flush()

        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        for i, movie in enumerate(movies):
            screen = screens[i % len(screens)]
            # Movies sharing a screen are staggered by 3h (longer than any film) so they never overlap.
            stagger = 3 * (i // len(screens))
            for j, (days, hour) in enumerate(SHOW_HOURS[i % 2 :: 2]):
                show = Show(
                    movie_id=movie.id,
                    screen_id=screen.id,
                    starts_at=today + timedelta(days=days + j, hours=hour + stagger),
                    price_cents=1200 + 300 * (i % 3),
                )
                session.add(show)
                await session.flush()
                seat_ids = (await session.execute(select(Seat.id).where(Seat.screen_id == screen.id))).scalars()
                await session.execute(insert(ShowSeat), [{"show_id": show.id, "seat_id": s} for s in seat_ids])
    return True
