import random
import string
import re
import secrets

from django.utils import timezone
from django.db import models
from django.db.models.functions import Lower
from django_tenants.models import TenantMixin, DomainMixin
from decimal import Decimal
from datetime import date, timedelta
from django.contrib.auth.hashers import make_password, check_password
from django.db import DatabaseError

from .biometric_models import StaffBiometricCredential, StudentBiometricCredential
from axis_saas.utils.display_grade import get_student_display_grade

SCHOOL_FEATURE_CHOICES = [

    ('class_management', 'Class & Subject Management'),
    ('classes_management', 'Classes Management'),
    ('dashboard', 'Dashboard'),
    ('students', 'Students'),
    ('fee_collection', 'Fee Collection'),
    ('defaulters', 'Defaulters'),
    ('reports', 'Reports'),
    ('ai_assistant', 'AI Assistant'),
    ('stock_management', 'Stock Management'),
    ('fee_structure', 'Fee Structure'),
    ('fee_settings', 'Fee Settings'),
    ('family_payment', 'Family Payment'),
    ('staff_management', 'Staff Management'),
    ('timetable_management', 'Time‑Table Management'),
    ('leave_management', 'Leave Management'),
    ('attendance_management', 'Attendance Management'),
]

STUDENT_PORTAL_FEATURE_CHOICES = [
    ('student_dashboard', 'Dashboard'),
    ('student_attendance', 'Attendance'),
    ('student_profile', 'Profile'),
]

STAFF_PORTAL_FEATURE_CHOICES = [
    ('staff_dashboard', 'Dashboard'),
    ('staff_classes', 'Classes & Students'),
    ('staff_attendance', 'Attendance'),
    ('staff_profile', 'Profile & Password'),
    ('staff_notifications', 'Notifications'),
    ('staff_more', 'More'),
    ('staff_leave_management', 'Leave Management'),
]

FEATURE_CATEGORY_CHOICES = [
    ('desktop', 'Desktop'),
    ('mobile', 'Mobile'),
    ('staff_portal', 'Staff Portal'),
    ('student_portal', 'Student Portal'),
]

TENANT_TYPE_CHOICES = [
    ('wing_school', 'Wing School'),
    ('single_small_school', 'Single Small School'),
]

LEGACY_TENANT_TYPES = ('school',)

# ------------------- Tenant Model -------------------
class SchoolClient(TenantMixin):
    name = models.CharField(max_length=100, unique=True)
    created_on = models.DateField(auto_now_add=True)
    is_active = models.BooleanField(default=True)
    
    admin_username = models.CharField(max_length=150, default="admin_pending")
    admin_password = models.CharField(max_length=128, default="AxisFallback123!")
    school_logo = models.FileField(upload_to="school_logos/", blank=True, null=True)
    tenant_type = models.CharField(max_length=30, choices=TENANT_TYPE_CHOICES, default="wing_school")
    enabled_features = models.JSONField(default=list, blank=True, help_text="Select the school modules enabled for this tenant.")
    
    auto_create_schema = True
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._raw_password = None

    def set_password(self, raw_password):
        """Hash and store password, keeping raw for signals."""
        self._raw_password = raw_password
        self.admin_password = make_password(raw_password)

    def check_password(self, raw_password):
        """Verify raw password against stored hash or legacy plaintext."""
        if self.admin_password and self.is_password_hashed():
            return check_password(raw_password, self.admin_password)
        return raw_password == self.admin_password

    def is_password_hashed(self):
        """Return True if admin_password looks like a Django hash."""
        return bool(self.admin_password) and self.admin_password.startswith(('pbkdf2_sha256', 'bcrypt', 'argon2'))

    def save(self, *args, **kwargs):
        raw_password = getattr(self, '_raw_password', None)
        if raw_password:
            self.admin_password = make_password(raw_password)
        elif self.admin_password and not self.is_password_hashed():
            self._raw_password = self.admin_password
            self.admin_password = make_password(self.admin_password)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name}"

    def get_available_school_features(self):
        return [choice[0] for choice in SCHOOL_FEATURE_CHOICES]

    def is_feature_enabled(self, feature_key, channel='desktop'):
        if self.tenant_type not in dict(TENANT_TYPE_CHOICES) and self.tenant_type not in LEGACY_TENANT_TYPES:
            return False
        if not self.enabled_features:
            return False
        if isinstance(self.enabled_features, list):
            return feature_key in self.enabled_features
        if not isinstance(self.enabled_features, dict):
            return False
        return feature_key in self.enabled_features.get(channel, [])

    def is_channel_enabled(self, channel):
        if isinstance(self.enabled_features, list):
            return bool(self.enabled_features)
        if not isinstance(self.enabled_features, dict):
            return False
        return bool(self.enabled_features.get(channel))

    def is_student_portal_enabled(self):
        """Honor explicit student portal settings and legacy student access."""
        if isinstance(self.enabled_features, list):
            return bool(self.enabled_features)
        if not isinstance(self.enabled_features, dict):
            return False
        if 'student_portal' in self.enabled_features:
            return bool(self.enabled_features['student_portal'])
        return (
            self.is_feature_enabled('students', 'desktop')
            or self.is_feature_enabled('students', 'mobile')
        )

    def is_student_attendance_enabled(self):
        if not (
            self.is_feature_enabled('attendance_management', 'desktop')
            or self.is_feature_enabled('attendance_management', 'mobile')
        ):
            return False
        if isinstance(self.enabled_features, dict) and 'student_portal' in self.enabled_features:
            return 'student_attendance' in (self.enabled_features.get('student_portal') or [])
        return True

    
class SchoolDomain(DomainMixin):
    pass

# ------------------- Wing Categories -------------------
class WingCategory(models.Model):
    """Tenant-local campus/wing hierarchy used by wing-based schools."""
    name = models.CharField(max_length=100)
    parent = models.ForeignKey(
        'self', on_delete=models.CASCADE, null=True, blank=True,
        related_name='children',
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['parent__name', 'name']
        constraints = [
            models.UniqueConstraint(fields=['parent', 'name'], name='unique_wing_category_name'),
        ]

    def __str__(self):
        if not self.parent_id:
            return self.name
        try:
            parent_name = WingCategory.objects.filter(
                pk=self.parent_id,
            ).values_list('name', flat=True).first()
        except DatabaseError:
            parent_name = None
        return f"{parent_name} ({self.name})" if parent_name else self.name

# ------------------- Student Model -------------------
class Student(models.Model):
    STATUS_CHOICES = [
        ('active', 'Active'),
        ('suspended', 'Suspended'),
        ('graduated', 'Graduated'),
    ]
    GENDER_CHOICES = [
        ('male', 'Male'),
        ('female', 'Female'),
    ]
    
    name = models.CharField(max_length=150, db_index=True)
    father_name = models.CharField(max_length=150, db_index=True)
    father_cnic = models.CharField(max_length=15, help_text="35202-XXXXXXX-X", db_index=True)
    parent_mobile = models.CharField(max_length=15, db_index=True)
    grade = models.CharField(max_length=50, db_index=True)
    section = models.CharField(max_length=50, db_index=True)
    admission_date = models.DateField(default=timezone.now)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active')
    gender = models.CharField(max_length=10, choices=GENDER_CHOICES, blank=True, null=True)
    date_of_birth = models.DateField(blank=True, null=True)
    address = models.TextField(blank=True, null=True)
    photo = models.ImageField(upload_to="student_photos/", blank=True, null=True)
    notes = models.TextField(blank=True, null=True)
    roll_number = models.CharField(max_length=50, unique=True, blank=True, db_index=True)
    custom_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    enrolled_on = models.DateTimeField(auto_now_add=True)
    default_extra_charges = models.JSONField(default=list, blank=True, null=True)
    automation_enabled = models.BooleanField(default=False, help_text="Enable monthly auto‑generation of fees")
    school_class = models.ForeignKey('SchoolClass', on_delete=models.SET_NULL, null=True, blank=True, related_name='students')
    wing_category = models.ForeignKey('WingCategory', on_delete=models.SET_NULL, null=True, blank=True, related_name='students')
    biometric_login_enabled = models.BooleanField(
        default=True,
        help_text='Allow this student to register and use biometric login.',
    )

    def save(self, *args, **kwargs):
        from django.db import transaction, IntegrityError

        # If school_class is set, update grade and section from it
        if self.school_class:
            self.grade = get_student_display_grade(self)
            self.section = self.school_class.section

        # STUDENT_CUSTOM_FEE_ZERO_FIX_V1:
        # The FeeStructure fallback must only run on CREATE. On UPDATE
        # an explicit custom_fee=0 (admin intentionally waived the fee)
        # must be preserved. The previous `not self.pk or self.custom_fee == 0`
        # silently re-applied the grade fee on every edit, ignoring the
        # admin's explicit zero.
        if not self.pk:
            base = FeeStructure.objects.filter(grade=self.grade).first()
            if base and (self.custom_fee is None or self.custom_fee == 0):
                self.custom_fee = base.monthly_fee

        # STUDENT_ROLL_NUMBER_RACE_FIX_V1:
        # The old code read the last row without a lock, so two
        # concurrent creates both computed the same next number and
        # collided on the unique constraint -> uncaught IntegrityError.
        # We now (a) allocate inside a transaction that locks the last
        # row, (b) verify the candidate is unused, and (c) retry on
        # IntegrityError before falling back to a timestamp-based
        # unique number. Non-numeric roll numbers are handled by
        # scanning upward from the previously observed maximum.
        saved_here = False
        if not self.roll_number:
            allocated_roll_number = False
            for _attempt in range(5):
                try:
                    with transaction.atomic():
                        last = (
                            Student.objects
                            .select_for_update()
                            .order_by('-id')
                            .first()
                        )
                        if last and last.roll_number and last.roll_number.isdigit():
                            candidate = str(int(last.roll_number) + 1)
                        else:
                            candidate = '1001'
                        while Student.objects.filter(roll_number=candidate).exists():
                            if candidate.isdigit():
                                candidate = str(int(candidate) + 1)
                            else:
                                candidate = candidate + '-1'
                        self.roll_number = candidate
                        allocated_roll_number = True
                        super().save(*args, **kwargs)
                        saved_here = True
                        break
                except IntegrityError:
                    # Lost the race — clear and retry.
                    self.roll_number = None
                    continue
            if not allocated_roll_number:
                # Last-ditch fallback: timestamp-based unique number.
                import time as _t
                self.roll_number = f"R{int(_t.time() * 1000)}"
        is_new = self.pk is None
        if not saved_here:
            super().save(*args, **kwargs)
        try:
            credential = self.ensure_student_credential(force_new=is_new)
            if credential:
                self._generated_password = getattr(credential, 'raw_password', None)
                self._generated_username = credential.username
        except Exception:
            pass

    def generate_unique_student_username(self):
        base = self.name.strip().lower().replace(' ', '.')
        if not base:
            base = 'student'
        base = re.sub(r'[^a-z0-9_.-]+', '.', base).strip('.')
        while True:
            suffix = ''.join(secrets.choice(string.digits) for _ in range(4))
            username = f'{base}.{suffix}'
            if not StudentCredential.objects.filter(username=username).exists():
                return username

    def generate_student_password(self):
        alphabet = string.ascii_letters + string.digits + '!@#$%^&*'
        while True:
            password = ''.join(secrets.choice(alphabet) for _ in range(14))
            if (any(c.isupper() for c in password)
                    and any(c.islower() for c in password)
                    and any(c.isdigit() for c in password)
                    and any(c in '!@#$%^&*' for c in password)):
                return password

    def ensure_student_credential(self, force_new=False):
        from django.db import connection
        from django_tenants.utils import schema_context
        if not self.pk:
            return None
        schema_name = getattr(connection, 'schema_name', None) or 'public'
        with schema_context('public'):
            credential = StudentCredential.objects.filter(
                student_id=self.pk,
                schema_name=schema_name,
            ).first()
            if credential is None or force_new:
                raw_password = self.generate_student_password()
                username = self.generate_unique_student_username()
                credential = StudentCredential(
                    username=username,
                    student_id=self.pk,
                    schema_name=schema_name,
                )
                credential.set_password(raw_password)
                credential.save()
                credential.raw_password = raw_password
                credential.visible_password = raw_password
                self._generated_password = raw_password
                self._generated_username = username
            else:
                credential.raw_password = credential.visible_password
            return credential

    def __str__(self):
        return f"{self.name} ({self.roll_number})"

# ------------------- Fee Structure -------------------
class FeeStructure(models.Model):
    grade = models.CharField(max_length=50, unique=True)
    monthly_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.grade} - ₹{self.monthly_fee}"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        Student.objects.filter(grade=self.grade).update(custom_fee=self.monthly_fee)

# ------------------- Fee Record (Monthly) -------------------
class FeeRecord(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('partial', 'Partially Paid'),
        ('paid', 'Paid'),
        ('overdue', 'Overdue'),
        ('waived', 'Waived'),
    ]
    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name='fee_records')
    month = models.PositiveSmallIntegerField()
    year = models.PositiveSmallIntegerField()
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    paid_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    due_date = models.DateField()
    due_date_offset = models.PositiveSmallIntegerField(default=15, help_text="Days after generation when fee is due")
    late_fee_per_day = models.DecimalField(max_digits=6, decimal_places=2, default=0.00, help_text="Late fee amount applied per day")
    late_fee_accrued = models.DecimalField(max_digits=10, decimal_places=2, default=0.00, help_text="Accrued late fee amount for overdue days")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    remarks = models.TextField(blank=True, null=True)
    extra_charges = models.JSONField(default=list, blank=True, null=True)

    class Meta:
        unique_together = ['student', 'month', 'year']
        ordering = ['-year', '-month']
        indexes = [
            models.Index(fields=['student', 'month', 'year']),
            models.Index(fields=['status', 'due_date']),
            models.Index(fields=['year', 'month']),
        ]

    @property
    def remaining(self):
        return self.amount - self.paid_amount
    @property
    def total_amount(self):
        """Total fee = base + extra charges + late fee accrued"""
        from decimal import Decimal
        extras = sum(Decimal(str(ch.get('amount', 0))) for ch in (self.extra_charges or []))
        late_fee = self.late_fee_accrued
        if not isinstance(late_fee, Decimal):
            late_fee = Decimal(str(late_fee)) if late_fee is not None else Decimal('0')
        return self.amount + extras + late_fee
    @property
    def remaining_total(self):
        from decimal import Decimal
        return self.total_amount - Decimal(str(self.paid_amount))

    @property
    def is_fully_paid(self):
        return self.paid_amount >= self.amount

    def save(self, *args, **kwargs):
        # STUDENT_FEERECORD_DUE_DATE_COERCE_FIX_V1: a caller can
        # construct a FeeRecord with `due_date` as a string (raw
        # JSON payload, bulk import, test fixture). The old code
        # silently set it to None on any parse failure, which then
        # blew up on the model's NOT NULL constraint with a
        # confusing IntegrityError. We now raise a clear
        # ValidationError instead so the real problem is visible.
        if isinstance(self.due_date, str):
            from datetime import datetime as _dt
            from django.core.exceptions import ValidationError
            _s = self.due_date.strip()
            if not _s:
                raise ValidationError(
                    "due_date is required (received an empty string)."
                )
            try:
                self.due_date = _dt.strptime(
                    _s, '%Y-%m-%d'
                ).date()
            except (TypeError, ValueError):
                raise ValidationError(
                    f"Invalid due_date: {self.due_date!r}. "
                    f"Expected YYYY-MM-DD."
                )
        # Use total_amount (base + extras) for status
        if self.remaining_total <= 0:
            self.status = 'paid'
        elif self.paid_amount > 0:
            self.status = 'partial'
        elif self.due_date is not None and date.today() > self.due_date and self.paid_amount == 0:
            self.status = 'overdue'
        else:
            self.status = 'pending'
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.student.name} - {self.month}/{self.year} - {self.get_status_display()}"

# ------------------- Payment Transaction -------------------
class PaymentTransaction(models.Model):
    PAYMENT_MODE_CHOICES = [
        ('cash', 'Cash'),
        ('bank_transfer', 'Bank Transfer'),
        ('cheque', 'Cheque'),
        ('online', 'Online'),
    ]
    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name='payments')
    fee_records = models.ManyToManyField(FeeRecord, related_name='payments')
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    payment_date = models.DateField(auto_now_add=True)
    payment_mode = models.CharField(max_length=20, choices=PAYMENT_MODE_CHOICES, default='cash')
    payment_type = models.CharField(max_length=20, default='full')
    receipt_number = models.CharField(max_length=50, unique=True, blank=True, db_index=True)
    remarks = models.TextField(blank=True, null=True)
    extra_charges = models.JSONField(default=list, blank=True, null=True)
    created_by = models.CharField(max_length=150, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['student', 'payment_date']),
            models.Index(fields=['payment_date']),
        ]

    def save(self, *args, **kwargs):
        if not self.receipt_number:
            today = date.today()
            prefix = f"RCPT-{today.strftime('%Y%m%d')}"
            last = PaymentTransaction.objects.filter(receipt_number__startswith=prefix).count()
            self.receipt_number = f"{prefix}-{last+1:04d}"
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.receipt_number} - {self.student.name} - ₹{self.amount}"

# ------------------- Sale Items -------------------
class SaleItem(models.Model):
    payment = models.ForeignKey('PaymentTransaction', on_delete=models.CASCADE, related_name='sale_items')
    product = models.ForeignKey('Product', on_delete=models.SET_NULL, null=True, blank=True, related_name='sale_items')
    name = models.CharField(max_length=200)
    quantity = models.PositiveIntegerField(default=0)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    line_total = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=['payment', 'product']),
            models.Index(fields=['product', 'created_at']),
        ]

    def __str__(self):
        return f"{self.name} x{self.quantity} - {self.line_total}"


# ------------------- School Fee Settings -------------------
class SchoolFeeSettings(models.Model):
    fee_generation_day = models.PositiveSmallIntegerField(default=1, help_text="Day of month (1-31)")
    due_date_offset = models.PositiveSmallIntegerField(default=15, help_text="Days after generation when fee is due")
    late_fee_penalty = models.DecimalField(max_digits=5, decimal_places=2, default=0.00, help_text="Penalty %")
    default_extra_charges = models.JSONField(default=list, blank=True, null=True, help_text="Common charges used for future vouchers")
    automation_enabled = models.BooleanField(default=False, help_text="Enable monthly auto‑generation of fees")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return "Fee Settings"

    class Meta:
        verbose_name_plural = "Fee Settings"

# ------------------- Stock Management Models -------------------
class ProductCategory(models.Model):
    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True, null=True)

    class Meta:
        verbose_name_plural = "Product Categories"

    def __str__(self):
        return self.name

class Product(models.Model):
    category = models.ForeignKey(ProductCategory, on_delete=models.CASCADE, related_name='products')
    name = models.CharField(max_length=200)
    sku = models.CharField(max_length=50, unique=True, blank=True)
    selling_price = models.DecimalField(max_digits=10, decimal_places=2)
    quantity = models.PositiveIntegerField(default=0)
    notes = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        if not self.sku:
            import time
            self.sku = f"SKU-{int(time.time())}-{self.category.id if self.category else 0}"
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name} ({self.sku})"

# ------------------- Manual Generation Log -------------------
class ManualGenerationLog(models.Model):
    LOG_TYPE_CHOICES = [
        ('manual', 'Manual'),
        ('auto', 'Auto'),
    ]
    month = models.PositiveSmallIntegerField()
    year = models.PositiveSmallIntegerField()
    created_count = models.PositiveIntegerField(default=0)
    skipped_existing = models.PositiveIntegerField(default=0)
    skipped_no_fee = models.PositiveIntegerField(default=0)
    generated_at = models.DateTimeField(auto_now_add=True)
    triggered_by = models.CharField(max_length=150, blank=True, null=True)
    log_type = models.CharField(max_length=10, choices=LOG_TYPE_CHOICES, default='manual', help_text="Type of generation (manual or auto)")

    class Meta:
        ordering = ['-generated_at']

    def __str__(self):
        return f"{self.month}/{self.year} - {self.get_log_type_display()} - {self.generated_at.strftime('%Y-%m-%d %H:%M')}"

# ------------------- Notification Model -------------------
class Notification(models.Model):
    message = models.CharField(max_length=255)
    link = models.CharField(max_length=255, blank=True, null=True)
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    extra_data = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.message[:50]


class StudentCredential(models.Model):
    """Authentication record for students across public-school tenants."""

    username = models.CharField(max_length=150, unique=True)
    password = models.CharField(max_length=128)
    visible_password = models.CharField(max_length=128, blank=True, null=True)
    student_id = models.PositiveIntegerField()
    schema_name = models.CharField(max_length=63)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_login = models.DateTimeField(null=True, blank=True)
    failed_attempts = models.PositiveIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['username']
        constraints = [
            models.UniqueConstraint(
                fields=['student_id', 'schema_name'],
                name='axis_unique_student_portal_credential',
            )
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.raw_password = None

    def check_password(self, raw_password):
        return check_password(raw_password, self.password)

    def increment_failed_attempts(self):
        self.failed_attempts = (self.failed_attempts or 0) + 1
        if self.failed_attempts >= 5:
            from datetime import timedelta
            self.locked_until = timezone.now() + timedelta(minutes=15)
        self.save(update_fields=['failed_attempts', 'locked_until'])
        return self.failed_attempts

    def reset_failed_attempts(self):
        self.failed_attempts = 0
        self.locked_until = None
        self.save(update_fields=['failed_attempts', 'locked_until'])

    def set_password(self, raw_password):
        self.raw_password = raw_password
        self.visible_password = raw_password
        self.password = make_password(raw_password)

    def __str__(self):
        return f"{self.username} ({self.schema_name})"


class StaffCredential(models.Model):
    """Authentication record for staff across all public-school tenants."""
    username = models.CharField(max_length=150, unique=True)
    password = models.CharField(max_length=128)
    visible_password = models.CharField(max_length=128, blank=True, null=True)
    staff_id = models.PositiveIntegerField()
    schema_name = models.CharField(max_length=63)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_login = models.DateTimeField(null=True, blank=True)
    failed_attempts = models.PositiveIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['username']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.raw_password = None

    def check_password(self, raw_password):
        return check_password(raw_password, self.password)

    def increment_failed_attempts(self):
        self.failed_attempts = (self.failed_attempts or 0) + 1
        if self.failed_attempts >= 5:
            from datetime import timedelta
            self.locked_until = timezone.now() + timedelta(minutes=15)
        self.save(update_fields=['failed_attempts', 'locked_until'])
        return self.failed_attempts

    def reset_failed_attempts(self):
        self.failed_attempts = 0
        self.locked_until = None
        self.save(update_fields=['failed_attempts', 'locked_until'])

    def set_password(self, raw_password):
        self.raw_password = raw_password
        self.visible_password = raw_password
        self.password = make_password(raw_password)

    def __str__(self):
        return f"{self.username} ({self.schema_name})"


# ------------------- Staff Model -------------------
class Staff(models.Model):
    GENDER_CHOICES = [
        ('male', 'Male'),
        ('female', 'Female'),
        ('other', 'Other'),
    ]
    DEPARTMENT_CHOICES = [
        ('admin', 'Administration'),
        ('teaching', 'Teaching'),
        ('support', 'Support Staff'),
        ('other', 'Other'),
    ]
    ROLE_CHOICES = [
        ('teacher', 'Teacher'),
        ('class_teacher', 'Class Teacher'),
        ('subject_teacher', 'Subject Teacher'),
        ('admin', 'Admin'),
    ]
    STATUS_CHOICES = [
        ('active', 'Active'),
        ('inactive', 'Inactive'),
    ]

    staff_id = models.CharField(max_length=20, unique=True, blank=True)
    first_name = models.CharField(max_length=100)
    last_name = models.CharField(max_length=100)
    full_name = models.CharField(max_length=200, blank=True)  # computed
    gender = models.CharField(max_length=10, choices=GENDER_CHOICES, blank=True, null=True)
    date_of_birth = models.DateField(blank=True, null=True)
    cnic = models.CharField(max_length=20, blank=True, null=True)
    email = models.EmailField(unique=True, blank=True, null=True)
    job_title = models.CharField(max_length=100)
    department = models.CharField(max_length=50, choices=DEPARTMENT_CHOICES, default='teaching')
    role = models.CharField(max_length=30, choices=ROLE_CHOICES, default='teacher')
    can_mark_attendance = models.BooleanField(default=True)
    can_view_fees = models.BooleanField(default=False)
    hire_date = models.DateField(default=timezone.now)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active')
    phone = models.CharField(max_length=15, blank=True, null=True)
    address = models.TextField(blank=True, null=True)
    photo = models.ImageField(upload_to='staff_photos/', blank=True, null=True)
    notes = models.TextField(blank=True, null=True)
    # ========== STAFF_BIOMETRIC_ADMIN_CONTROL_V1 ==========
    # Per-staff switch that only the school admin can flip.
    # True  -> the staff member must register & use biometric to sign in.
    # False -> biometric is bypassed; username + password login only.
    biometric_login_enabled = models.BooleanField(
        default=True,
        help_text=(
            "If True (default), this staff member must register and use "
            "biometric (fingerprint / Face ID / passkey) to sign in. "
            "If False, biometric is bypassed and the staff member signs "
            "in with username and password only. Managed by the school "
            "admin from the staff profile page."
        ),
    )
    # =====================================================
    created_on = models.DateTimeField(auto_now_add=True)
    updated_on = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_on']

    def generate_unique_username(self):
        base = f"{self.first_name.strip().lower()}.{self.last_name.strip().lower()}".replace(' ', '.')
        if not base or base == '.':
            base = 'staff'
        while True:
            suffix = ''.join(random.choice(string.digits) for _ in range(4))
            username = f"{base}.{suffix}"
            if not StaffCredential.objects.filter(username=username).exists():
                return username

    def generate_password(self):
        alphabet = string.ascii_letters + string.digits + '!@#$%^&*'
        while True:
            password = ''.join(random.choice(alphabet) for _ in range(14))
            if any(c.isupper() for c in password) and any(c.islower() for c in password) and any(c.isdigit() for c in password) and any(c in '!@#$%^&*' for c in password):
                return password

    def ensure_staff_credential(self, force_new=False):
        from django.db import connection
        from django_tenants.utils import schema_context
        if not self.pk:
            return None
        schema_name = getattr(connection, 'schema_name', None) or 'public'
        with schema_context('public'):
            credential = StaffCredential.objects.filter(staff_id=self.pk, schema_name=schema_name).first()
            if credential is None or force_new:
                raw_password = self.generate_password()
                username = self.generate_unique_username()
                credential = StaffCredential(username=username, staff_id=self.pk, schema_name=schema_name)
                credential.set_password(raw_password)
                credential.is_active = True
                credential.save()
                credential.raw_password = raw_password
                credential.visible_password = raw_password
                self._generated_password = raw_password
                self._generated_username = username
            else:
                credential.raw_password = getattr(self, '_generated_password', None) or credential.visible_password
                if credential.raw_password is None:
                    credential.raw_password = None
            return credential

    def get_public_credential(self, schema_name=None):
        from django_tenants.utils import schema_context
        tenant_schema = schema_name or getattr(__import__('django.db').db.connection, 'schema_name', None) or 'public'
        with schema_context('public'):
            credential = StaffCredential.objects.filter(staff_id=self.pk, schema_name=tenant_schema).first()
            if credential is not None and getattr(self, '_generated_password', None):
                credential.raw_password = self._generated_password
            elif credential is not None and not hasattr(credential, 'raw_password'):
                credential.raw_password = None
            return credential

    def save(self, *args, **kwargs):
        if not self.staff_id:
            last = Staff.objects.order_by('id').last()
            if last and last.staff_id and last.staff_id.isdigit():
                self.staff_id = str(int(last.staff_id) + 1)
            else:
                self.staff_id = "1001"
        self.full_name = f"{self.first_name} {self.last_name}".strip()
        is_new = self.pk is None
        super().save(*args, **kwargs)
        self._generated_password = None
        self._generated_username = None
        try:
            credential = self.ensure_staff_credential(force_new=is_new)
            if credential:
                self._generated_password = getattr(credential, 'raw_password', None)
                self._generated_username = credential.username
        except Exception:
            pass

    @property
    def is_online(self):
        from django.core.cache import cache
        from django.db import connection
        schema_name = getattr(connection, 'schema_name', None) or 'public'
        session_key = cache.get(f'staff_online:{schema_name}:{self.pk}')
        return bool(session_key)

    def logout_session(self):
        from django.core.cache import cache
        from django.db import connection
        from django_tenants.utils import schema_context

        from axis_saas.session_backend import SessionStore

        schema_name = getattr(connection, 'schema_name', None) or 'public'
        keys = cache.get(f'staff_session_keys:{schema_name}:{self.pk}', [])
        if isinstance(keys, str):
            keys = [keys]

        for key in list(keys):
            try:
                with schema_context('public'):
                    session = SessionStore(session_key=key)
                    session.flush()
            except Exception:
                pass

        cache.set(f'staff_session_token:{schema_name}:{self.pk}', 'logged_out', 300)
        cache.delete(f'staff_online:{schema_name}:{self.pk}')
        cache.delete(f'staff_session_keys:{schema_name}:{self.pk}')

    def __str__(self):
        return f"{self.full_name} ({self.staff_id})"


# ========== LEAVE MANAGEMENT (LEAVE_MANAGEMENT_V1) ==========

class LeavePolicy(models.Model):
    """Tenant-wide leave settings. Singleton per tenant schema.

    LEAVE_MANAGEMENT_HARDENING_V3: replaced the "pk=1" convention with a
    proper boolean singleton column and a DB constraint, so a bug or a
    manual INSERT can never create a second row. `LeavePolicy.current()`
    is the safe entry point.
    """
    is_singleton = models.BooleanField(
        default=True, unique=True, editable=False,
    )
    max_leaves_per_month = models.PositiveIntegerField(
        default=4,
        help_text="Maximum leave days a staff member can take in a calendar month.",
    )
    max_leaves_per_week = models.PositiveIntegerField(
        default=1,
        help_text="Maximum leave days a staff member can take in a single week.",
    )
    max_consecutive_days = models.PositiveIntegerField(
        default=7,
        help_text="Maximum days a single leave request may span.",
    )
    allow_backdated = models.BooleanField(
        default=False,
        help_text="Allow staff to apply for leaves starting in the past.",
    )
    # LEAVE_SUSPENSION_V1 ------------------------------------------------
    count_approved_only = models.BooleanField(
        default=True,
        help_text=(
            "If True, only APPROVED leaves count towards the monthly/"
            "weekly quota. If False, PENDING leaves count too. "
            "Rejected/Cancelled never count."
        ),
    )
    max_rejections_before_suspension = models.PositiveIntegerField(
        default=3,
        help_text=(
            "Number of rejected leave requests (since the last "
            "suspension) that automatically triggers a new suspension. "
            "0 disables auto-suspension."
        ),
    )
    suspension_days = models.PositiveIntegerField(
        default=7,
        help_text=(
            "Length (in days) of an auto-triggered suspension. The "
            "admin can always lift the suspension earlier."
        ),
    )
    # LEAVE_MANAGEMENT_HARDENING_V3 -------------------------------------
    count_working_days_only = models.BooleanField(
        default=True,
        help_text=(
            "If True, weekly/monthly quota counters skip the tenant's "
            "WeeklyHoliday days. If False, calendar days are counted."
        ),
    )
    # --------------------------------------------------------------------
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Leave Policy'
        verbose_name_plural = 'Leave Policies'

    def __str__(self):
        return "Leave Policy"

    @classmethod
    def current(cls):
        """Return the singleton LeavePolicy row for this schema.

        Safe under concurrent access thanks to the UNIQUE constraint on
        `is_singleton`. Callers that intend to *mutate* the row should
        wrap their work in a `transaction.atomic()` block and re-fetch
        it with `select_for_update()` (see `leave_policy_save`).
        """
        obj, _ = cls.objects.get_or_create(
            is_singleton=True,
            defaults={},
        )
        return obj


class LeaveRequest(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('cancelled', 'Cancelled'),
    ]
    LEAVE_TYPE_CHOICES = [
        ('casual', 'Casual Leave'),
        ('sick', 'Sick Leave'),
        ('annual', 'Annual Leave'),
        ('emergency', 'Emergency Leave'),
        ('other', 'Other'),
    ]

    staff = models.ForeignKey(
        'Staff',
        on_delete=models.CASCADE,
        related_name='leave_requests',
    )
    leave_type = models.CharField(
        max_length=20,
        choices=LEAVE_TYPE_CHOICES,
        default='casual',
    )
    title = models.CharField(max_length=200)
    reason = models.TextField()
    start_date = models.DateField()
    end_date = models.DateField()
    total_days = models.PositiveIntegerField(default=1)
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='pending',
    )
    reviewed_by = models.CharField(max_length=150, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    admin_remarks = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['staff', 'status']),
            models.Index(fields=['status', 'start_date']),
        ]

    def __str__(self):
        return f"{self.staff.full_name if self.staff else '?'} - {self.start_date} to {self.end_date} ({self.status})"


class LeaveSuspension(models.Model):
    """A temporary or permanent block that prevents a staff member from
    submitting new leave requests.

    A suspension is active while `is_active=True` AND (today between
    `start_date` and `end_date`, inclusive). `end_date=None` means the
    suspension is permanent until the admin explicitly lifts it.

    Suspensions are created either automatically (when a staff member's
    rejection count crosses the tenant policy threshold) or manually by
    an admin, regardless of that staff member's current leave status.
    """
    staff = models.ForeignKey(
        'Staff',
        on_delete=models.CASCADE,
        related_name='leave_suspensions',
    )
    reason = models.TextField(blank=True)
    start_date = models.DateField(default=date.today)
    end_date = models.DateField(
        null=True, blank=True,
        help_text="NULL = permanent until admin lifts it.",
    )
    is_active = models.BooleanField(default=True)
    auto_triggered = models.BooleanField(default=False)
    created_by = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    lifted_at = models.DateTimeField(null=True, blank=True)
    lifted_by = models.CharField(max_length=150, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['staff', 'is_active']),
        ]

    def is_currently_active(self, on_date=None):
        if not self.is_active:
            return False
        if on_date is None:
            on_date = date.today()
        if on_date < self.start_date:
            return False
        if self.end_date is not None and on_date > self.end_date:
            return False
        return True

    def __str__(self):
        span = 'permanent' if self.end_date is None else f'until {self.end_date}'
        return f"{self.staff.full_name if self.staff else '?'} suspended {span}"


class StudentAttendance(models.Model):
    STATUS_CHOICES = [
        ('present', 'Present'),
        ('absent', 'Absent'),
        ('late', 'Late'),
        ('half_day', 'Half Day'),
        ('excused', 'Excused/Leave'),
        ('holiday', 'Holiday'),
    ]
    SOURCE_CHOICES = [
        ('teacher', 'Teacher'),
        ('admin', 'Admin'),
        ('biometric', 'Biometric'),
        ('auto_leave', 'Auto (Leave)'),
        ('auto_absent', 'Auto (Absent)'),
        ('auto_system', 'Auto (System Present)'),
    ]

    student = models.ForeignKey('Student', on_delete=models.CASCADE,
                                related_name='attendance_records')
    school_class = models.ForeignKey('SchoolClass', on_delete=models.CASCADE,
                                     related_name='attendance_records')
    date = models.DateField(default=timezone.localdate, db_index=True)

    # ATTENDANCE_PRODUCTION_V2: period-aware markers
    period_order = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="NULL = full-day mark; 1..N = period slot in timetable.",
    )
    period_timetable = models.ForeignKey(
        'PeriodsTimetable', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='attendance_records',
    )

    status = models.CharField(max_length=20, choices=STATUS_CHOICES,
                              default='present')

    # Original marker (kept for backwards compatibility with v1 code)
    teacher = models.ForeignKey(
        'Staff', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='marked_attendance',
    )
    # v2 marker chain
    marked_by = models.ForeignKey(
        'Staff', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='attendance_marked_by',
    )
    marked_at = models.DateTimeField(null=True, blank=True)
    modified_by = models.ForeignKey(
        'Staff', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='attendance_modified_by',
    )
    modified_at = models.DateTimeField(null=True, blank=True)
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES,
                              default='teacher')

    remarks = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-date', 'student__name']
        constraints = [
            models.UniqueConstraint(
                fields=['student', 'date', 'period_order'],
                name='unique_student_date_period',
            ),
            models.UniqueConstraint(
                fields=['student', 'date'],
                condition=models.Q(period_order__isnull=True),
                name='unique_student_date_fullday',
            ),
        ]
        indexes = [
            models.Index(fields=['school_class', 'date']),
            models.Index(fields=['student', 'date']),
            models.Index(fields=['date', 'status']),
        ]

    def __str__(self):
        p = f" P{self.period_order}" if self.period_order else ""
        return (f"{self.student.name} - {self.date}{p} - "
                f"{self.get_status_display()}")


# ========== CLASS & SUBJECT MANAGEMENT ==========
class SchoolClass(models.Model):
    """Represents a class (e.g., Grade 5, Section A)."""
    name = models.CharField(max_length=100, help_text="Class name, e.g., 'Grade 5'")
    section = models.CharField(max_length=10, blank=True, help_text="Section, e.g., 'A'")
    description = models.TextField(blank=True, null=True)
    class_teacher = models.ForeignKey("Staff", on_delete=models.SET_NULL, null=True, blank=True, related_name="class_teacher_of")
    wing_category = models.ForeignKey('WingCategory', on_delete=models.SET_NULL, null=True, blank=True, related_name='classes')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name', 'section']
        constraints = [
            models.UniqueConstraint(
                fields=['wing_category', 'name', 'section'],
                name='unique_class_per_wing_category',
            ),
        ]

    def __str__(self):
        label = f"{self.name} - {self.section}" if self.section else self.name
        try:
            wing_name = self.wing_category.name if self.wing_category_id else None
        except WingCategory.DoesNotExist:
            wing_name = None
        if wing_name:
            return f"{wing_name} | {label}"
        return label
    def normalize_fields(self):
        """Normalize name to title case and section to uppercase."""
        if self.name:
            self.name = self.name.strip().title()
        if self.section:
            self.section = self.section.strip().upper()

    def clean(self):
        self.normalize_fields()
        # Case-insensitive uniqueness check
        if self.pk:
            existing = SchoolClass.objects.filter(
                name__iexact=self.name,
                section__iexact=self.section,
                wing_category=self.wing_category,
            ).exclude(pk=self.pk)
        else:
            existing = SchoolClass.objects.filter(
                name__iexact=self.name,
                section__iexact=self.section,
                wing_category=self.wing_category,
            )
        if existing.exists():
            from django.core.exceptions import ValidationError
            raise ValidationError(f"A class with name '{self.name}' and section '{self.section}' already exists (case-insensitive).")

    def save(self, *args, **kwargs):
        self.normalize_fields()
        self.full_clean()
        super().save(*args, **kwargs)

class Subject(models.Model):
    """Represents a subject (e.g., Mathematics)."""
    name = models.CharField(max_length=100)
    code = models.CharField(max_length=20, unique=True, blank=True)
    description = models.TextField(blank=True, null=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name
    def normalize_fields(self):
        if self.name:
            self.name = self.name.strip().title()

    def clean(self):
        self.normalize_fields()
        if self.pk:
            existing = Subject.objects.filter(name__iexact=self.name).exclude(pk=self.pk)
        else:
            existing = Subject.objects.filter(name__iexact=self.name)
        if existing.exists():
            from django.core.exceptions import ValidationError
            raise ValidationError(f"A subject with name '{self.name}' already exists (case-insensitive).")

    def save(self, *args, **kwargs):
        self.normalize_fields()
        if not self.code:
            import time
            self.code = f"SUBJ-{int(time.time())}"
        self.full_clean()
        super().save(*args, **kwargs)

class ClassSubject(models.Model):
    """Links a subject to a class and assigns a teacher."""
    school_class = models.ForeignKey(SchoolClass, on_delete=models.CASCADE, related_name='class_subjects')
    subject = models.ForeignKey(Subject, on_delete=models.CASCADE, related_name='class_subjects')
    teacher = models.ForeignKey('Staff', on_delete=models.SET_NULL, null=True, blank=True, related_name='class_subjects', limit_choices_to={'status': 'active'})
    academic_year = models.CharField(max_length=20, blank=True, help_text="e.g., 2024-2025")
    weekly_periods = models.PositiveSmallIntegerField(
        default=0,
        help_text="Target number of periods per week; zero means not configured.",
    )
    periods_per_lesson = models.PositiveSmallIntegerField(
        default=1,
        help_text="Adjacent periods required for each lesson.",
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ['school_class', 'subject']
        ordering = ['school_class', 'subject']
        constraints = [
            models.CheckConstraint(
                check=models.Q(periods_per_lesson__gte=1),
                name='class_subject_periods_per_lesson_positive',
            ),
            models.CheckConstraint(
                check=models.Q(periods_per_lesson__lte=4),
                name='class_subject_periods_per_lesson_max',
            ),
            models.CheckConstraint(
                check=models.Q(weekly_periods__lte=60),
                name='class_subject_weekly_periods_max',
            ),
        ]
# ========== TIME-TABLE MANAGEMENT MODELS ==========

class AcademicCalendar(models.Model):
    """Defines working days, school timings, and period settings for a tenant."""
    working_days = models.JSONField(default=list, help_text="List of integers 0-6 (Monday=0 to Sunday=6) representing working days.")
    school_start_time = models.TimeField(default='08:00:00')
    school_end_time = models.TimeField(default='14:00:00')
    period_duration = models.PositiveIntegerField(default=45, help_text="Duration in minutes for each period.")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "Academic Calendars"

    def __str__(self):
        return f"Calendar (working days: {self.working_days})"

    @classmethod
    def get_calendar(cls):
        """Return the single calendar instance for the tenant, create if not exists."""
        calendar, _ = cls.objects.get_or_create(pk=1)
        return calendar


class Holiday(models.Model):
    """Holidays and vacations."""
    date = models.DateField()
    name = models.CharField(max_length=100)
    is_recurring = models.BooleanField(default=False, help_text="If true, this holiday repeats every year.")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['date']

    def __str__(self):
        return f"{self.name} ({self.date})"


class Period(models.Model):
    """A time slot (lecture period) within the school day."""
    order = models.PositiveIntegerField(help_text="Order of the period in the day (1, 2, 3, ...).")
    start_time = models.TimeField()
    end_time = models.TimeField()
    name = models.CharField(max_length=50, blank=True, help_text="Optional name, e.g., 'Period 1'")
    academic_calendar = models.ForeignKey(AcademicCalendar, on_delete=models.CASCADE, related_name='periods')

    class Meta:
        ordering = ['order']
        unique_together = [('academic_calendar', 'order')]

    def __str__(self):
        return f"Period {self.order} ({self.start_time.strftime('%H:%M')} - {self.end_time.strftime('%H:%M')})"


class TimetableEntry(models.Model):
    """Assigns a subject and teacher to a specific period, day, and class."""
    DAY_CHOICES = [
        (0, 'Monday'),
        (1, 'Tuesday'),
        (2, 'Wednesday'),
        (3, 'Thursday'),
        (4, 'Friday'),
        (5, 'Saturday'),
        (6, 'Sunday'),
    ]
    school_class = models.ForeignKey('SchoolClass', on_delete=models.CASCADE, related_name='timetable_entries')
    day_of_week = models.IntegerField(choices=DAY_CHOICES)
    period = models.ForeignKey(Period, on_delete=models.CASCADE, related_name='timetable_entries')
    subject = models.ForeignKey('Subject', on_delete=models.CASCADE, related_name='timetable_entries')
    teacher = models.ForeignKey('Staff', on_delete=models.CASCADE, related_name='timetable_entries')
    academic_year = models.CharField(max_length=20, blank=True, help_text="e.g., 2024-2025")

    class Meta:
        unique_together = [('school_class', 'day_of_week', 'period')]  # One subject per period per class
        indexes = [
            models.Index(fields=['school_class', 'day_of_week']),
            models.Index(fields=['teacher', 'day_of_week', 'period']),
        ]

    def __str__(self):
        return f"{self.school_class} - {self.get_day_of_week_display()} - {self.period} - {self.subject} ({self.teacher})"



class DaySchedule(models.Model):
    """Per‑day schedule for a tenant's academic calendar, supporting multiple slots per day."""
    DAY_CHOICES = [
        (0, 'Monday'),
        (1, 'Tuesday'),
        (2, 'Wednesday'),
        (3, 'Thursday'),
        (4, 'Friday'),
        (5, 'Saturday'),
        (6, 'Sunday'),
    ]
    academic_calendar = models.ForeignKey(
        'AcademicCalendar', on_delete=models.CASCADE,
        related_name='day_schedules'
    )
    day_of_week = models.IntegerField(choices=DAY_CHOICES)
    order = models.PositiveIntegerField(default=0, help_text="Order of this slot within the day")
    # TIMETABLE_FK_REFACTOR_V1: label is now a real FK, not a text copy.
    # Renaming a ScheduleLabel propagates automatically; deleting one is
    # blocked while any DaySchedule still points at it.
    label = models.ForeignKey(
        'ScheduleLabel',
        on_delete=models.PROTECT,
        related_name='day_schedules',
        help_text="The ScheduleLabel this slot belongs to.",
    )
    start_time = models.TimeField(default='08:00:00')
    end_time = models.TimeField(default='14:00:00')
    periods = models.PositiveIntegerField(default=8, help_text="Number of periods on this day.")
    duration = models.PositiveIntegerField(default=45, help_text="Duration per period in minutes.")
    is_active = models.BooleanField(default=True)
    # TIMETABLE_OPTIMISTIC_LOCK_V1: used to detect concurrent edits.
    # Null on legacy rows created before this field existed; the save
    # endpoint treats a NULL updated_at as "no version info — allow
    # overwrite" so pre-V5 data doesn't hard-fail on first edit.
    updated_at = models.DateTimeField(auto_now=True, null=True, blank=True)

    break_after = models.PositiveIntegerField(null=True, blank=True, help_text="After which period (1-indexed) the break occurs.")
    break_duration = models.PositiveIntegerField(default=0, help_text="Duration of break in minutes.")

    class Meta:
        ordering = ['day_of_week', 'order']
        # A label may only be scheduled ONCE per day (e.g. "Senior" on Tue).
        # Same label on OTHER days is allowed, and different labels may
        # share the same day.
        # TIMETABLE_FK_REFACTOR_V1: the label is now a FK, so the natural
        # (label, calendar, day) key is a plain unique constraint. Case
        # variants of the same string can no longer exist because they
        # resolve to the same ScheduleLabel row.
        constraints = [
            models.UniqueConstraint(
                fields=['label', 'academic_calendar', 'day_of_week'],
                name='unique_label_per_day',
            ),
        ]

    def __str__(self):
        label_part = f" ({self.label})" if self.label else ""
        return f"{self.get_day_of_week_display()}{label_part} - {self.start_time} to {self.end_time} ({self.periods} periods)"



# ========== HOLIDAY MANAGEMENT MODELS ==========

class WeeklyHoliday(models.Model):
    """A holiday that repeats every week on a specific day."""
    DAY_CHOICES = [
        (0, 'Monday'),
        (1, 'Tuesday'),
        (2, 'Wednesday'),
        (3, 'Thursday'),
        (4, 'Friday'),
        (5, 'Saturday'),
        (6, 'Sunday'),
    ]
    day_of_week = models.IntegerField(choices=DAY_CHOICES, unique=True)
    label = models.CharField(max_length=100, help_text="e.g., 'Weekend'")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['day_of_week']

    def __str__(self):
        return f"{self.get_day_of_week_display()} - {self.label}"


class AnnualHoliday(models.Model):
    """A holiday that repeats annually on a specific month/day (e.g., 14 August)."""
    month = models.PositiveSmallIntegerField(help_text="Month (1-12)")
    day = models.PositiveSmallIntegerField(help_text="Day (1-31)")
    label = models.CharField(max_length=100)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['month', 'day']
        unique_together = [['month', 'day']]

    def __str__(self):
        return f"{self.label} ({self.month}/{self.day})"


class Vacation(models.Model):
    """A vacation period with start and end dates (e.g., Summer/Winter vacations)."""
    name = models.CharField(max_length=100)
    start_date = models.DateField()
    end_date = models.DateField()
    description = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['start_date']

    def __str__(self):
        return f"{self.name} ({self.start_date} - {self.end_date})"


# ========== SCHEDULE LABEL (FIXED REUSABLE LABELS FOR DAY SCHEDULES) ==========

class ScheduleLabel(models.Model):
    """
    Reusable fixed label used to group day-schedules (e.g. 'Senior', 'Junior',
    'Morning Shift'). Users pick a label from this table instead of free-typing.
    DaySchedule.label continues to store the label text (CharField) so existing
    rows stay valid even if a ScheduleLabel is later deleted.
    """
    name = models.CharField(max_length=50, unique=True)
    description = models.CharField(max_length=150, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        constraints = [
            # TIMETABLE_FK_REFACTOR_V1: the API already enforced this in
            # Python. Move the guarantee down to the DB so admin/shell
            # writes can't sneak a case-variant in.
            models.UniqueConstraint(Lower('name'), name='unique_schedulelabel_name_ci'),
        ]

    def __str__(self):
        return self.name


# ========== PERSISTED PERIODS TIMETABLES (used by Assign-to-Class) ==========

class PeriodsTimetable(models.Model):
    """
    Persisted periods timetable. Previously stored per-session; now in DB so
    that timetables can be assigned to classes and shared across admin sessions.
    Shape of `days` matches the JSON previously stored in the session:
      [
        {
          'day_of_week': int,
          'day_label': str,
          'start': 'HH:MM',
          'end': 'HH:MM',
          'periods_count': int,
          'break_after': int|None,
          'break_duration': int,
          'periods': [
            {'order': int|None, 'start': 'HH:MM', 'end': 'HH:MM',
             'duration': int, 'is_break': bool},
            ...
          ]
        }, ...
      ]
    """
    title = models.CharField(max_length=150)
    # TIMETABLE_FK_REFACTOR_V1: FK to the canonical label.
    label = models.ForeignKey(
        'ScheduleLabel',
        on_delete=models.PROTECT,
        related_name='periods_timetables',
    )
    break_duration = models.PositiveIntegerField(default=0)
    days = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['title']
        verbose_name = 'Periods Timetable'
        verbose_name_plural = 'Periods Timetables'

    def __str__(self):
        return self.title


class ClassTimetableAssignment(models.Model):
    """
    Assigns a PeriodsTimetable to a SchoolClass.

    ASSIGN_MULTI_TIMETABLE_V1: a class may now have MULTIPLE
    timetables assigned, but they MUST all share the same
    ScheduleLabel. The same timetable cannot be assigned to
    the same class twice (enforced by UniqueConstraint).
    The same-label rule itself is enforced in
    views/timetable_assignments.api_assign_timetable, because
    it is not expressible as a simple DB constraint.
    """
    school_class = models.ForeignKey(
        'SchoolClass',
        on_delete=models.CASCADE,
        related_name='timetable_assignments',
    )
    timetable = models.ForeignKey(
        PeriodsTimetable,
        on_delete=models.CASCADE,
        related_name='class_assignments',
    )
    assigned_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-assigned_at']
        constraints = [
            models.UniqueConstraint(
                fields=['school_class', 'timetable'],
                name='unique_class_timetable_assignment',
            ),
        ]

    def __str__(self):
        return f"{self.school_class} -> {self.timetable.title}"


class TimetableRoom(models.Model):
    """A bookable teaching space, optionally restricted to a campus or wing."""
    ROOM_TYPES = [
        ('classroom', 'Classroom'),
        ('science_lab', 'Science laboratory'),
        ('computer_lab', 'Computer laboratory'),
        ('library', 'Library'),
        ('sports', 'Sports facility'),
        ('other', 'Other'),
    ]

    name = models.CharField(max_length=100)
    code = models.CharField(max_length=30, blank=True)
    room_type = models.CharField(
        max_length=20, choices=ROOM_TYPES, default='classroom',
    )
    capacity = models.PositiveIntegerField(null=True, blank=True)
    wing_category = models.ForeignKey(
        'WingCategory',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='timetable_rooms',
        help_text="Leave blank for a room shared across all campuses.",
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['wing_category__name', 'name']
        indexes = [
            models.Index(fields=['is_active', 'room_type']),
        ]
        constraints = [
            models.UniqueConstraint(
                Lower('name'),
                'wing_category',
                condition=models.Q(wing_category__isnull=False),
                name='unique_scoped_timetable_room_name_ci',
            ),
            models.UniqueConstraint(
                Lower('name'),
                condition=models.Q(wing_category__isnull=True),
                name='unique_shared_timetable_room_name_ci',
            ),
        ]

    def __str__(self):
        return self.name


class TimetableTeacherAvailability(models.Model):
    """Recurring weekly time during which a teacher cannot be scheduled."""
    DAY_CHOICES = [
        (0, 'Monday'), (1, 'Tuesday'), (2, 'Wednesday'),
        (3, 'Thursday'), (4, 'Friday'), (5, 'Saturday'), (6, 'Sunday'),
    ]

    teacher = models.ForeignKey(
        'Staff',
        on_delete=models.CASCADE,
        related_name='timetable_unavailability',
    )
    day_of_week = models.PositiveSmallIntegerField(choices=DAY_CHOICES)
    start_time = models.TimeField()
    end_time = models.TimeField()
    reason = models.CharField(max_length=150, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['teacher__full_name', 'day_of_week', 'start_time']
        constraints = [
            models.CheckConstraint(
                check=models.Q(start_time__lt=models.F('end_time')),
                name='teacher_availability_positive_interval',
            ),
        ]
        indexes = [
            models.Index(fields=['teacher', 'day_of_week', 'is_active']),
        ]

    def __str__(self):
        return (
            f'{self.teacher} unavailable on '
            f'{self.get_day_of_week_display()} {self.start_time}-{self.end_time}'
        )


# ========== PERIOD TEACHER ASSIGNMENTS (ASSIGN_TEACHERS_v1) ==========

class PeriodTeacherAssignment(models.Model):
    """Assigns a subject (with its class-subject teacher) to one period slot
    (day_of_week + period_order) of a class's periods timetable."""
    DAY_CHOICES = [
        (0, 'Monday'), (1, 'Tuesday'), (2, 'Wednesday'),
        (3, 'Thursday'), (4, 'Friday'), (5, 'Saturday'), (6, 'Sunday'),
    ]

    school_class = models.ForeignKey(
        'SchoolClass',
        on_delete=models.CASCADE,
        related_name='period_teacher_assignments',
    )
    day_of_week = models.IntegerField(choices=DAY_CHOICES)
    period_order = models.PositiveIntegerField()
    subject = models.ForeignKey(
        'Subject',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='period_teacher_assignments',
    )
    teacher = models.ForeignKey(
        'Staff',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='period_teacher_assignments',
    )
    room = models.ForeignKey(
        TimetableRoom,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='period_assignments',
    )
    # ASSIGN_TEACHERS_HARDENING_V2: audit trail for admin actions.
    created_by = models.CharField(max_length=150, blank=True, default='')
    updated_by = models.CharField(max_length=150, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['school_class', 'day_of_week', 'period_order']
        unique_together = [('school_class', 'day_of_week', 'period_order')]

    def __str__(self):
        subject_name = self.subject.name if self.subject else '—'
        return f"{self.school_class} | D{self.day_of_week} P{self.period_order}: {subject_name}"


class TimetablePublication(models.Model):
    """Immutable snapshot of the timetable published to the school."""
    title = models.CharField(max_length=120)
    academic_year = models.CharField(max_length=20, blank=True)
    snapshot = models.JSONField(default=list)
    entry_count = models.PositiveIntegerField(default=0)
    published_by = models.CharField(max_length=150, blank=True)
    published_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-published_at', '-id']

    def __str__(self):
        return f"{self.title} ({self.published_at:%Y-%m-%d %H:%M})"


# ========== SUBSTITUTE FIXTURES (SUBSTITUTE_FIXTURE_V1) ==========

class SubstituteAssignment(models.Model):
    """One-day substitute / fixture assignment.

    When a teacher has an approved leave that covers `date`, another
    teacher who is FREE at that exact (day_of_week, period_order) can be
    assigned as a substitute for the absent teacher's period in a
    specific class. This is scoped to a single calendar date — it does
    NOT modify PeriodTeacherAssignment.
    """
    DAY_CHOICES = [
        (0, 'Monday'), (1, 'Tuesday'), (2, 'Wednesday'),
        (3, 'Thursday'), (4, 'Friday'), (5, 'Saturday'), (6, 'Sunday'),
    ]

    absent_teacher = models.ForeignKey(
        'Staff',
        on_delete=models.CASCADE,
        related_name='substitute_absences',
    )
    substitute_teacher = models.ForeignKey(
        'Staff',
        on_delete=models.CASCADE,
        related_name='substitute_assignments',
    )
    school_class = models.ForeignKey(
        'SchoolClass',
        on_delete=models.CASCADE,
        related_name='substitute_assignments',
    )
    subject = models.ForeignKey(
        'Subject',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='substitute_assignments',
    )
    day_of_week = models.IntegerField(choices=DAY_CHOICES)
    period_order = models.PositiveIntegerField()
    # HARDENING_V5: use the project's local timezone. The previous
    # default (datetime.date.today) reads the system clock, which
    # on a UTC server returns *yesterday* between 00:00 and 05:00
    # PKT. The views already pass `date` explicitly, so this only
    # affects admin-panel and ORM-created rows.
    date = models.DateField(default=timezone.localdate)
    reason = models.CharField(max_length=255, blank=True, default='')
    created_by = models.CharField(max_length=150, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-date', 'day_of_week', 'period_order']
        unique_together = [
            ('school_class', 'day_of_week', 'period_order', 'date'),
        ]

    def __str__(self):
        sub = self.substitute_teacher.full_name if self.substitute_teacher else '?'
        abs_ = self.absent_teacher.full_name if self.absent_teacher else '?'
        return (
            f"{self.date} P{self.period_order} "
            f"{self.school_class}: {abs_} → {sub}"
        )


# =====================================================================
# ATTENDANCE_PRODUCTION_V2 MODELS
# ---------------------------------------------------------------------
# Period-aware student attendance, teacher check-in/out attendance,
# student leave, admin override audit, and a tenant policy singleton.
# =====================================================================


class StaffAttendance(models.Model):
    """One row per staff member per calendar day.

    Records check-in / check-out times and the derived status. The
    biometric login flow writes here automatically (source='biometric');
    admins can manually correct any row (source='admin'); approved
    leave auto-fills here (source='auto_leave'); holidays/weekends are
    stamped by a management command (source='holiday_auto').
    """
    STATUS_CHOICES = [
        ('present', 'Present'),
        ('absent', 'Absent'),
        ('late', 'Late'),
        ('half_day', 'Half Day'),
        ('on_leave', 'On Leave'),
        ('holiday', 'Holiday'),
        ('weekend', 'Weekend'),
    ]
    SOURCE_CHOICES = [
        ('biometric', 'Biometric'),
        ('manual', 'Manual'),
        ('auto_leave', 'Auto (Leave)'),
        ('holiday_auto', 'Holiday Auto'),
        ('admin', 'Admin'),
    ]

    staff = models.ForeignKey('Staff', on_delete=models.CASCADE,
                              related_name='staff_attendance_records')
    date = models.DateField(default=timezone.localdate, db_index=True)
    check_in = models.DateTimeField(null=True, blank=True)
    check_out = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES,
                              default='present')
    late_minutes = models.PositiveIntegerField(default=0)
    worked_minutes = models.PositiveIntegerField(default=0)
    marked_by = models.ForeignKey(
        'Staff', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='staff_attendance_marked',
    )
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES,
                              default='manual')
    remarks = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [('staff', 'date')]
        ordering = ['-date']
        indexes = [
            models.Index(fields=['staff', 'date']),
            models.Index(fields=['date', 'status']),
        ]

    def __str__(self):
        return f"{self.staff.full_name} - {self.date} - {self.get_status_display()}"


class StudentLeave(models.Model):
    """Parent / admin / staff applied leave for a student.

    When a StudentLeave is approved, the signal in signals.py auto-marks
    the student's attendance rows as 'excused' for every covered date so
    a teacher never has to remember to click "leave" in the register.
    """
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('cancelled', 'Cancelled'),
    ]
    LEAVE_TYPE_CHOICES = [
        ('sick', 'Sick Leave'),
        ('casual', 'Casual Leave'),
        ('family', 'Family Emergency'),
        ('other', 'Other'),
    ]

    student = models.ForeignKey('Student', on_delete=models.CASCADE,
                                related_name='leave_requests')
    leave_type = models.CharField(max_length=20, choices=LEAVE_TYPE_CHOICES,
                                  default='casual')
    title = models.CharField(max_length=200)
    reason = models.TextField()
    start_date = models.DateField()
    end_date = models.DateField()
    total_days = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES,
                              default='pending')
    applied_by = models.CharField(max_length=150, blank=True)
    reviewed_by = models.ForeignKey(
        'Staff', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='reviewed_student_leaves',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    admin_remarks = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['student', 'status']),
            models.Index(fields=['status', 'start_date']),
        ]

    def __str__(self):
        return (f"{self.student.name} - {self.start_date} to "
                f"{self.end_date} ({self.status})")

    def is_active_on(self, on_date):
        return (self.status == 'approved'
                and self.start_date <= on_date <= self.end_date)


class AttendanceAuditLog(models.Model):
    """Immutable record of every override to a StudentAttendance row.

    A teacher's first mark creates a 'create' row. Any subsequent edit —
    whether by the same teacher or an admin — writes an 'update' row
    with old_status / new_status. Deletes are logged as 'delete'. Bulk
    class-wide corrections are logged as 'bulk_update'.
    """
    ACTION_CHOICES = [
        ('create', 'Create'),
        ('update', 'Update'),
        ('delete', 'Delete'),
        ('bulk_update', 'Bulk Update'),
    ]

    attendance = models.ForeignKey(
        'StudentAttendance', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='audit_logs',
    )
    student_id_snapshot = models.PositiveIntegerField(null=True, blank=True)
    date_snapshot = models.DateField(null=True, blank=True)
    period_snapshot = models.PositiveIntegerField(null=True, blank=True)

    action = models.CharField(max_length=20, choices=ACTION_CHOICES)
    old_status = models.CharField(max_length=20, blank=True)
    new_status = models.CharField(max_length=20, blank=True)

    changed_by = models.ForeignKey(
        'Staff', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='attendance_audit',
    )
    changed_by_name = models.CharField(max_length=150, blank=True)
    changed_at = models.DateTimeField(auto_now_add=True)
    reason = models.TextField(blank=True)

    class Meta:
        ordering = ['-changed_at']
        indexes = [
            models.Index(fields=['changed_at']),
            models.Index(fields=['student_id_snapshot', 'date_snapshot']),
        ]

    def __str__(self):
        return (f"{self.action} student={self.student_id_snapshot} "
                f"{self.date_snapshot} @ {self.changed_at}")


class AttendancePolicy(models.Model):
    """Tenant-wide attendance configuration (singleton)."""
    MODE_CHOICES = [
        ('daily', 'Daily'),
        ('period_wise', 'Period-wise'),
        ('both', 'Both'),
    ]

    is_singleton = models.BooleanField(default=True, unique=True,
                                       editable=False)
    attendance_mode = models.CharField(max_length=20, choices=MODE_CHOICES,
                                       default='both')
    late_threshold_minutes = models.PositiveIntegerField(default=10)
    low_attendance_threshold = models.DecimalField(
        max_digits=5, decimal_places=2, default=75.00,
        help_text="Percentage below which a student is a low-attendance defaulter.",
    )
    auto_mark_absent_at = models.TimeField(
        null=True, blank=True,
        help_text="If set, cron marks unmarked students absent at this time.",
    )
    notify_parents_on_absent = models.BooleanField(default=True)
    notify_after_periods = models.PositiveIntegerField(default=2)
    allow_teacher_backdate_days = models.PositiveIntegerField(default=1)
    require_admin_approval = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Attendance Policy'
        verbose_name_plural = 'Attendance Policies'

    def __str__(self):
        return "Attendance Policy"

    @classmethod
    def current(cls):
        obj, _ = cls.objects.get_or_create(is_singleton=True, defaults={})
        return obj


# =====================================================================
# STAFF_ATTENDANCE_OVERHAUL_V1
# ---------------------------------------------------------------------
# Per-class attendance authority for the class teacher, controlled by
# the school admin from the attendance dashboard, plus a per-(class,
# date) edit counter that enforces the max-edits-per-date limit.
# =====================================================================


class ClassTeacherAttendancePermission(models.Model):
    """Per-class attendance authority for the class teacher.

    Only one row per SchoolClass. Created lazily on first access via
    :meth:`for_class`. Admin edits this row from the admin attendance
    dashboard.
    """
    BACKDATE_ACCESS_CHOICES = [
        ('none', "None - Only today's attendance"),
        ('read', 'Read only - View past, cannot edit'),
        ('read_write', 'Read & Write - View and edit past'),
    ]

    school_class = models.OneToOneField(
        'SchoolClass',
        on_delete=models.CASCADE,
        related_name='attendance_permission',
    )
    backdate_access = models.CharField(
        max_length=20,
        choices=BACKDATE_ACCESS_CHOICES,
        default='none',
        help_text=(
            "What the class teacher can do with past attendance. "
            "'none' = today only; 'read' = view-only history; "
            "'read_write' = view and edit history."
        ),
    )
    max_edits_per_date = models.PositiveIntegerField(
        default=1,
        help_text=(
            "Maximum number of times the class teacher can edit a "
            "single date's attendance before it permanently locks "
            "for the class teacher."
        ),
    )
    view_history_days = models.PositiveIntegerField(
        default=30,
        help_text=(
            "How many days back the class teacher can view the "
            "attendance records for this class."
        ),
    )
    edit_history_days = models.PositiveIntegerField(
        default=5,
        help_text=(
            "How many days back the class teacher can edit the "
            "attendance records for this class."
        ),
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.CharField(max_length=150, blank=True, default='')

    class Meta:
        verbose_name = 'Class Teacher Attendance Permission'
        verbose_name_plural = 'Class Teacher Attendance Permissions'

    def __str__(self):
        return f"Attendance permission for {self.school_class}"

    @classmethod
    def for_class(cls, school_class):
        """Return the permission row for this class, creating defaults
        if it does not exist yet."""
        if school_class is None:
            return None
        obj, _ = cls.objects.get_or_create(school_class=school_class)
        return obj


class ClassTeacherEditQuota(models.Model):
    """Per-(class, date) counter of how many times the class teacher has
    edited the attendance. When this counter reaches the value of
    ClassTeacherAttendancePermission.max_edits_per_date, that specific
    date is permanently locked for the class teacher. Admin edits do
    NOT increment this counter and are never locked out.
    """
    school_class = models.ForeignKey(
        'SchoolClass',
        on_delete=models.CASCADE,
        related_name='attendance_edit_quotas',
    )
    date = models.DateField()
    teacher_edit_count = models.PositiveIntegerField(default=0)
    last_teacher_edit_at = models.DateTimeField(null=True, blank=True)
    last_teacher_edit_by_id = models.PositiveIntegerField(
        null=True, blank=True,
    )
    last_teacher_edit_by_name = models.CharField(
        max_length=150, blank=True, default='',
    )

    class Meta:
        unique_together = [('school_class', 'date')]
        ordering = ['-date']
        indexes = [
            models.Index(fields=['school_class', 'date']),
        ]

    def __str__(self):
        return (
            f"{self.school_class} {self.date} "
            f"(teacher edits: {self.teacher_edit_count})"
        )

    @classmethod
    def for_class_date(cls, school_class, on_date):
        obj, _ = cls.objects.get_or_create(
            school_class=school_class, date=on_date,
        )
        return obj
