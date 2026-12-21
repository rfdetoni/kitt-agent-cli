"""Classify processing locality, independently of gateway bind address."""
from kitt.domain.local_model import is_local_profile


def profile_processing_is_local(profile) -> bool:
    return is_local_profile(profile)
