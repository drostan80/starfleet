"""The quality profile new shows and films are added with, by its name (user 2026-12-30).

Sonarr and Radarr give a profile made again a new number, so a number in the settings goes stale:
adding a film failed on 2026-12-24 because Radarr no longer had its profile 7. `lcars.ini` holds
the name; the number is looked up when something is added. A number alone still works."""


class ProfileError(Exception):
    """The profile in the settings does not exist (any more)."""


def profile_id(client, name: str | None, number: int | None, service: str) -> int | None:
    """The number of the profile called `name`, or `number` when no name is set. `client`: open."""
    if not name:
        return number
    known = {p["name"]: p["id"] for p in client.quality_profiles()}
    wanted = name.strip().casefold()
    for known_name, found in known.items():
        if known_name.strip().casefold() == wanted:
            return found
    raise ProfileError(
        f'{service} has no quality profile called "{name}" (it was renamed or removed).'
        f" It has: {', '.join(known) or 'none'}. Change the name in lcars.ini")
