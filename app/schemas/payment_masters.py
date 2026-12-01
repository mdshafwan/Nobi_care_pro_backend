from typing import Annotated, List, Optional

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from pydantic.alias_generators import to_camel


# Method code: uppercase letters, digits and underscore. Stored on every ledger row, so it is locked after creation.
MethodCode = Annotated[
    str,
    StringConstraints(strip_whitespace=True, pattern=r"^[A-Z][A-Z0-9_]{1,19}$"),
]
MethodLabel = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=50),
]
ReferenceLabel = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=60),
]
TypeLabel = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=100),
]
SortOrder = Field(default=0, ge=0, le=9999)


class _CamelOut(BaseModel):
    """Responses go out in camelCase, the same as the other routers."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        from_attributes=True,
    )


class _CamelInput(BaseModel):
    """
    Requests come in as camelCase. Unknown fields are refused, so a request
    that tries to change a locked field (for example the method code) gets a 422.
    """

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        extra="forbid",
    )


# ---------- Responses ----------


class PaymentTypeOut(_CamelOut):
    id: int
    label: str
    is_active: bool
    sort_order: int


class PaymentMethodOut(_CamelOut):
    code: str
    label: str
    requires_reference: bool
    reference_label: Optional[str] = None
    is_active: bool
    sort_order: int
    types: List[PaymentTypeOut] = Field(default_factory=list)


# ---------- Requests: payment methods ----------


class PaymentMethodCreate(_CamelInput):
    code: MethodCode
    label: MethodLabel
    requires_reference: bool = False
    reference_label: Optional[ReferenceLabel] = None
    is_active: bool = True
    sort_order: int = SortOrder


class PaymentMethodUpdate(_CamelInput):
    # No code field here on purpose. Sending "code" returns 422.
    # Only fields that are sent are changed (the router uses exclude_unset).
    label: Optional[MethodLabel] = None
    requires_reference: Optional[bool] = None
    reference_label: Optional[ReferenceLabel] = None
    is_active: Optional[bool] = None
    sort_order: Optional[int] = Field(default=None, ge=0, le=9999)


# ---------- Requests: payment types ----------


class PaymentTypeCreate(_CamelInput):
    label: TypeLabel
    sort_order: int = SortOrder


class PaymentTypeUpdate(_CamelInput):
    label: Optional[TypeLabel] = None
    is_active: Optional[bool] = None
    sort_order: Optional[int] = Field(default=None, ge=0, le=9999)