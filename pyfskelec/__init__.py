"""Public package interface for the PyFskElec client library."""

from __future__ import annotations

from .client import ArmMEClient
from .exceptions import ArmMEAuthError, ArmMEError, ArmMERequestError
from .models import (
    ApiFailure,
    CompanyInfo,
    ComSettingStatus,
    DeviceCapability,
    DeviceConfigNames,
    DeviceOpenInfo,
    DeviceProperties,
    DeviceSummary,
    OperationResult,
    PartitionAccess,
    PartitionStatus,
    PingResult,
    TokenBundle,
    ZoneStatus,
)

__all__ = [
    "ApiFailure",
    "ArmMEAuthError",
    "ArmMEClient",
    "ArmMEError",
    "ArmMERequestError",
    "ComSettingStatus",
    "CompanyInfo",
    "DeviceCapability",
    "DeviceConfigNames",
    "DeviceOpenInfo",
    "DeviceProperties",
    "DeviceSummary",
    "OperationResult",
    "PartitionAccess",
    "PartitionStatus",
    "PingResult",
    "TokenBundle",
    "ZoneStatus",
]
