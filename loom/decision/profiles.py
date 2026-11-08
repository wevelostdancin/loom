"""Validated admission envelopes beyond the E. coli WGS pack (docs/pilot.md D4).

The gate refuses to auto-run an organism unless a human has validated an
envelope for it: an owner, a known-good run and the reference it was validated
against. That record is a deployment artifact (YAML), not code, so a lab can
add its own organism without editing the gate.

A profile only ADMITS: it never overrides the snapshot, sample, sequence,
reference or preflight conditions, which keep their own checks. A profile that
is not validated, or that matches another assay, changes nothing.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

__all__ = ["EnvelopeProfile", "find_profile", "load_profiles"]

#: Assays an envelope may cover today. WGS is the only one with a validated
#: pack; a new assay is a new profile after its own calibration.
_ASSAYS = ("wgs",)


class EnvelopeProfile(BaseModel):
    """One organism/assay a human has validated for automatic admission."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    organism: str = Field(min_length=1, max_length=200)
    assay: str = "wgs"
    #: Only a validated profile admits; a draft is documentation.
    validated: bool = False
    #: Who validated it (a person or a lab), for the decision record.
    owner: str = ""
    #: The run id whose evidence justified the validation.
    known_good_run: str = ""
    #: The registry identity (organism/assembly) it was validated against.
    reference: str = ""
    notes: str = ""

    @model_validator(mode="after")
    def _validated_needs_evidence(self) -> EnvelopeProfile:
        """A validated profile without evidence is a claim, not a validation."""
        if self.validated:
            missing = [
                name
                for name in ("owner", "known_good_run", "reference")
                if not getattr(self, name).strip()
            ]
            if missing:
                raise ValueError("a validated envelope profile needs " + ", ".join(missing))
        return self

    @field_validator("assay")
    @classmethod
    def _known_assay(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in _ASSAYS:
            raise ValueError(f"unknown assay {value!r}: known assays: {', '.join(_ASSAYS)}")
        return normalized

    @field_validator("organism")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("organism must not be blank")
        return stripped


def _key(value: str) -> str:
    return value.strip().casefold().replace("-", "_").replace(" ", "_")


def load_profiles(path: str | Path | None) -> tuple[EnvelopeProfile, ...]:
    """Load the envelope profiles of one deployment (a YAML list).

    A missing file means "no validated envelopes beyond the built-in pack":
    legitimate, and every other organism keeps asking. A malformed file is a
    configuration error and raises.
    """
    if path is None:
        return ()
    target = Path(path)
    if not target.is_file():
        return ()
    try:
        data = yaml.safe_load(target.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"{target}: invalid YAML: {exc}") from exc
    if data is None:
        return ()
    if not isinstance(data, list):
        raise ValueError(f"{target}: expected a YAML list of envelope profiles")
    profiles = tuple(EnvelopeProfile.model_validate(item) for item in data)
    seen: set[tuple[str, str]] = set()
    for profile in profiles:
        key = (_key(profile.organism), profile.assay)
        if key in seen:
            raise ValueError(
                f"{target}: duplicate envelope profile for {profile.organism}/{profile.assay}"
            )
        seen.add(key)
    return profiles


def find_profile(
    profiles: tuple[EnvelopeProfile, ...], organism: str, assay: str = "wgs"
) -> EnvelopeProfile | None:
    """The validated profile for one organism/assay, or None."""
    wanted_organism = _key(organism)
    wanted_assay = assay.strip().lower()
    for profile in profiles:
        if _key(profile.organism) == wanted_organism and profile.assay == wanted_assay:
            return profile
    return None
