from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


# EmailStr rechaza dominios reservados como .local. Ese dominio se usa
# intencionalmente para las cuentas seed de desarrollo de SelfIQ.
EMAIL_PATTERN = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"


class RegisterRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    email: str = Field(min_length=3, max_length=320, pattern=EMAIL_PATTERN)
    password: str = Field(min_length=8, max_length=128)
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    phone: str | None = Field(default=None, max_length=30)
    registration_token: str = Field(min_length=1, max_length=255)


class CustomerRegisterRequest(BaseModel):
    """Alta de cliente final. `role` no se acepta: si llega, Pydantic responde 422."""
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')

    email: str = Field(min_length=3, max_length=320, pattern=EMAIL_PATTERN)
    password: str = Field(min_length=8, max_length=128)
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    phone: str | None = Field(default=None, max_length=30)
    organization_slug: str | None = Field(default=None, max_length=100)
    organization_code: str | None = Field(default=None, max_length=50)


class CustomerBranchItem(BaseModel):
    id: str
    name: str
    address: str | None = None
    business_category: str | None = None
    max_capacity_people: int | None = None
    timezone: str | None = None
    opening_time: str | None = None
    closing_time: str | None = None
    operating_days: list[int] = [1, 2, 3, 4, 5, 6, 7]
    phone: str | None = None
    description: str | None = None
    is_temporarily_closed: bool = False
    is_open: bool | None = None
    is_online: bool = True
    schedule_status: str = 'unconfigured'
    schedule_label: str = 'Sin horario configurado'


class CustomerBranchesResponse(BaseModel):
    items: list[CustomerBranchItem]
    total: int
    page: int
    page_size: int
    total_pages: int


class CustomerProductItem(BaseModel):
    id: str
    name: str
    sku: str
    barcode: str | None = None
    description: str | None = None
    sale_price: float = 0.0
    category: str | None = None
    shelf_id: str | None = None
    shelf_name: str | None = None
    location_label: str | None = None
    has_guide: bool = False
    is_favorite: bool = False
    availability: str = 'no_data'
    availability_label: str = 'Sin información reciente'


class CustomerProductsResponse(BaseModel):
    items: list[CustomerProductItem]
    total: int
    page: int
    page_size: int
    total_pages: int


class CustomerShelfItem(BaseModel):
    id: str
    name: str
    location: str | None = None
    product_count: int = 0
    guide_count: int = 0


class CustomerShelvesResponse(BaseModel):
    items: list[CustomerShelfItem]
    total: int
    page: int
    page_size: int
    total_pages: int


class CustomerCategoriesResponse(BaseModel):
    categories: list[str]


class CustomerHomeResponse(BaseModel):
    branch_id: str
    branch_name: str
    occupancy: int | None
    measured_at: datetime | None
    age_seconds: int | None
    stale_after_seconds: int
    status: str
    has_catalog: bool = True
    occupancy_level: str | None = None
    max_capacity_people: int | None = None
    address: str | None = None
    business_category: str | None = None
    timezone: str | None = None
    opening_time: str | None = None
    closing_time: str | None = None
    operating_days: list[int] = [1, 2, 3, 4, 5, 6, 7]
    phone: str | None = None
    description: str | None = None
    is_temporarily_closed: bool = False
    is_open: bool | None = None
    is_online: bool = True
    schedule_status: str = 'unconfigured'
    schedule_label: str = 'Sin horario configurado'


class CustomerPurchaseItem(BaseModel):
    id: str
    sale_number: str
    occurred_at: datetime | None = None
    total: float
    status: str
    branch_name: str | None = None
    items: list[str] = []


class CustomerPurchasesResponse(BaseModel):
    items: list[CustomerPurchaseItem]
    total: int
    page: int
    page_size: int
    total_pages: int


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320, pattern=EMAIL_PATTERN)
    password: str


class UserResponse(BaseModel):
    id: str
    email: str = Field(min_length=3, max_length=320, pattern=EMAIL_PATTERN)
    first_name: str
    last_name: str
    phone_number: str | None = None
    is_superuser: bool
    account_status: str
    role: str
    organization_id: str
    branch_id: str | None = None


class ProfileUpdateRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    last_name: str | None = Field(default=None, min_length=1, max_length=100)
    email: str | None = Field(default=None, min_length=3, max_length=320, pattern=EMAIL_PATTERN)
    phone_number: str | None = Field(default=None, max_length=30)


class PasswordChangeRequest(BaseModel):
    # Sin str_strip_whitespace: los espacios forman parte de la contraseña.
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class MessageResponse(BaseModel):
    message: str


class CustomerCodeResponse(BaseModel):
    # Código vigente de la organización para el registro de clientes.
    # `None` significa que todavía no se generó; no es un código vacío.
    customer_code: str | None = None
    # Se conserva en la emisión para que las versiones anteriores de la app,
    # que leían este texto, sigan funcionando durante el despliegue.
    message: str | None = None


class NotificationPreferences(BaseModel):
    low_stock: bool = True
    capacity: bool = True
    temperature: bool = True
    offline: bool = True
    sound: bool = False


class NotificationPreferencesUpdate(BaseModel):
    low_stock: bool
    capacity: bool
    temperature: bool
    offline: bool
    sound: bool


class LoginResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    user: UserResponse


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=1, max_length=255)


class RefreshResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int


class LogoutRequest(BaseModel):
    refresh_token: str | None = Field(default=None, max_length=255)


class RegisterResponse(BaseModel):
    message: str
    user_id: str
    account_status: str


class BranchCreateRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    registration_token: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=2, max_length=150)
    address: str = Field(min_length=5, max_length=255)
    timezone: str = Field(min_length=1, max_length=64)
    category: str = Field(min_length=1, max_length=100)
    opening_time: str | None = Field(default=None, max_length=8)
    closing_time: str | None = Field(default=None, max_length=8)
    operating_days: list[int] | None = None
    max_capacity_people: int | None = Field(default=None, ge=1, le=100000)
    phone: str | None = Field(default=None, max_length=30)
    description: str | None = Field(default=None, max_length=400)


class BranchResponse(BaseModel):
    id: str
    name: str
    code: str
    address: str
    timezone: str
    category: str
    business_id: str


class BranchCreatedResponse(BranchResponse):
    # Returned only on creation; the original token isn't stored/recoverable.
    branch_token: str


class BusinessTokenResponse(BaseModel):
    business_id: str
    business_token: str


class PendingUserResponse(BaseModel):
    id: str
    email: str = Field(min_length=3, max_length=320, pattern=EMAIL_PATTERN)
    first_name: str
    last_name: str
    phone_number: str | None = None
    role: str
    account_status: str
    organization_id: str
    branch_id: str | None = None
    created_at: datetime


class BranchTokenResponse(BaseModel):
    branch_id: str
    branch_token: str
