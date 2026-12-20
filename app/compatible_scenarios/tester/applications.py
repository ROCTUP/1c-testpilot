"""Runtime settings for the application names used in an exported Tester project."""
from dataclasses import dataclass

from compatible_scenarios.errors import Failure


@dataclass(frozen=True)
class Binding:
    name: str
    title_pattern: str
    profile: str | None
    launch: bool
    host: str | None
    port: int | None
    version: str | None


def load(values):
    if values is None:
        return {}
    if not isinstance(values, dict):
        raise Failure('invalid_scenario', 'application_bindings must map application names to settings.')
    options = {}
    for name, binding in values.items():
        if not isinstance(name, str) or not name.strip() or '\0' in name:
            raise Failure('invalid_scenario', 'Each application binding needs a nonempty name.')
        if (not isinstance(binding, dict) or set(binding) - {'profile', 'window_title_pattern'}
                or any(not isinstance(value, str) or '\0' in value for value in binding.values())):
            raise Failure('invalid_scenario', 'An application binding accepts profile and window_title_pattern strings.')
        key = name.casefold()
        if key in options:
            raise Failure('ambiguous_application', 'Application binding names must be unique, ignoring case.')
        profile = binding.get('profile')
        if profile is not None and not profile.strip():
            raise Failure('invalid_profile', 'A binding profile must be a nonempty profile name.')
        options[key] = (name, binding.get('window_title_pattern', ''), profile)

    profiles = {}
    if any(profile is not None for _, _, profile in options.values()):
        import _profiles
        try:
            profiles, path = _profiles.load()
        except _profiles.ProfileError as exc:
            raise Failure(exc.code, str(exc)) from exc
        if path is None:
            raise Failure('profiles_not_configured', 'Configure the profiles named in application_bindings.')
    result = {}
    for key, (name, title, profile) in options.items():
        if profile is not None and profile not in profiles:
            raise Failure('profile_not_found', f'Unknown profile {profile!r} for application {name!r}.')
        settings = profiles[profile] if profile is not None else {}
        launch = 'base' in settings
        host = settings.get('host', '127.0.0.1') if profile is not None and not launch else None
        result[key] = Binding(name, title, profile, launch, host, settings.get('port'), settings.get('version'))
    return result
