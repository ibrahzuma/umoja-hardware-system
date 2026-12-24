import os

from django.contrib import admin
from django.urls import path, include
from rest_framework.routers import DefaultRouter
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

# Obscure the admin path. Set ADMIN_URL in the server .env to something
# unguessable (e.g. "ops-7f3k9/"). Falls back to the default only in DEBUG.
ADMIN_URL = os.environ.get('ADMIN_URL', 'admin/' if os.environ.get('DEBUG') == 'True' else 'manage-panel/')
if not ADMIN_URL.endswith('/'):
    ADMIN_URL += '/'

from apps.inventory.views import BranchViewSet, GodownViewSet, CategoryViewSet, ProductViewSet, StockViewSet, SupplierViewSet, PurchaseViewSet, StockTransferViewSet, PurchaseOrderViewSet, GoodsReceivedNoteViewSet, TruckViewSet, TruckAllocationViewSet, DriverViewSet, StockAdjustmentViewSet, TruckMaintenanceViewSet, TruckCostViewSet
from apps.sales.views import (SaleViewSet, SaleItemViewSet, TransactionViewSet,
                              CustomerViewSet, VehicleViewSet, QuotationViewSet,
                              SalesReturnViewSet)
from apps.finance.api_accounting import (
    AccountingAuditLogViewSet, AccountingReportViewSet, AccountingSettingsViewSet,
    CurrencyViewSet, ExchangeRateViewSet, FinancialYearViewSet, InvoiceViewSet,
    VoucherTypeViewSet,
)
from apps.finance.views import ExpenseViewSet, ExpenseCategoryViewSet, IncomeViewSet, TaxPaymentViewSet, SupplierPaymentViewSet, PaymentReceiptViewSet, BankAccountViewSet, PettyCashViewSet, PettyCashRequestViewSet, OtherPaymentViewSet, SalesLedgerViewSet, ProfitLossViewSet, CashFlowViewSet, BalanceSheetViewSet, LedgerAccountViewSet, VoucherViewSet, GeneralLedgerViewSet
from apps.users.views import UserViewSet, GroupViewSet, PermissionViewSet
from apps.crm.views import CrmCreditViewSet, CrmPaymentViewSet, CustomerRecordViewSet
from apps.core.api_views import ActivityViewSet, NotificationViewSet, DashboardViewSet
from apps.hr.views import (
    DepartmentViewSet, JobPositionViewSet, EmployeeViewSet, LeaveTypeViewSet,
    LeaveRequestViewSet, AttendanceRecordViewSet, PayrollPeriodViewSet,
    PayslipViewSet, EmployeeDocumentViewSet, PerformanceReviewViewSet,
    DisciplinaryActionViewSet,
)

router = DefaultRouter()
router.register(r'activities', ActivityViewSet)
router.register(r'notifications', NotificationViewSet, basename='notification')
router.register(r'dashboard', DashboardViewSet, basename='dashboard')
router.register(r'branches', BranchViewSet)
router.register(r'godowns', GodownViewSet)
router.register(r'categories', CategoryViewSet)
router.register(r'products', ProductViewSet)
router.register(r'stocks', StockViewSet)
router.register(r'suppliers', SupplierViewSet)
router.register(r'purchases', PurchaseViewSet)
router.register(r'purchase-orders', PurchaseOrderViewSet)
router.register(r'grns', GoodsReceivedNoteViewSet)
router.register(r'trucks', TruckViewSet)
router.register(r'truck-allocations', TruckAllocationViewSet)
router.register(r'truck-maintenance', TruckMaintenanceViewSet)
router.register(r'truck-costs', TruckCostViewSet)
router.register(r'drivers', DriverViewSet)
router.register(r'stock-adjustments', StockAdjustmentViewSet)
router.register(r'transfers', StockTransferViewSet)
router.register(r'customers', CustomerViewSet)
router.register(r'sales', SaleViewSet)
router.register(r'vehicles', VehicleViewSet)
router.register(r'sale-items', SaleItemViewSet)
router.register(r'transactions', TransactionViewSet)
router.register(r'expenses', ExpenseViewSet)
router.register(r'expense-categories', ExpenseCategoryViewSet)
router.register(r'bank-accounts', BankAccountViewSet)
router.register(r'income', IncomeViewSet)
router.register(r'users', UserViewSet)
router.register(r'roles', GroupViewSet)
router.register(r'permissions', PermissionViewSet)
router.register(r'quotations', QuotationViewSet)
router.register(r'sales-returns', SalesReturnViewSet)
router.register(r'taxes', TaxPaymentViewSet)
router.register(r'supplier-payments', SupplierPaymentViewSet)
router.register(r'payment-receipts', PaymentReceiptViewSet)
router.register(r'petty-cash', PettyCashViewSet)
router.register(r'petty-cash-requests', PettyCashRequestViewSet)
router.register(r'other-payments', OtherPaymentViewSet)
router.register(r'sales-ledger', SalesLedgerViewSet)
router.register(r'profit-loss', ProfitLossViewSet, basename='profit-loss')
router.register(r'cash-flow', CashFlowViewSet, basename='cash-flow')
router.register(r'balance-sheet', BalanceSheetViewSet, basename='balance-sheet')
router.register(r'ledger-accounts', LedgerAccountViewSet)
router.register(r'vouchers', VoucherViewSet)
router.register(r'general-ledger', GeneralLedgerViewSet)
# The accounting configuration, the invoice register and the audit trail.
router.register(r'currencies', CurrencyViewSet)
router.register(r'exchange-rates', ExchangeRateViewSet)
router.register(r'financial-years', FinancialYearViewSet)
router.register(r'voucher-types', VoucherTypeViewSet)
router.register(r'accounting-settings', AccountingSettingsViewSet)
router.register(r'ledger-invoices', InvoiceViewSet)
router.register(r'accounting-audit', AccountingAuditLogViewSet)
router.register(r'accounting-reports', AccountingReportViewSet, basename='accounting-reports')
# HR
router.register(r'departments', DepartmentViewSet)
router.register(r'job-positions', JobPositionViewSet)
router.register(r'employees', EmployeeViewSet)
router.register(r'leave-types', LeaveTypeViewSet)
router.register(r'leave-requests', LeaveRequestViewSet)
router.register(r'attendance', AttendanceRecordViewSet)
router.register(r'payroll-periods', PayrollPeriodViewSet)
router.register(r'payslips', PayslipViewSet)
router.register(r'employee-documents', EmployeeDocumentViewSet)
router.register(r'performance-reviews', PerformanceReviewViewSet)
router.register(r'disciplinary-actions', DisciplinaryActionViewSet)
# CRM
router.register(r'crm-records', CustomerRecordViewSet)
router.register(r'crm-payments', CrmPaymentViewSet)
router.register(r'crm-credits', CrmCreditViewSet)

urlpatterns = [
    path(ADMIN_URL, admin.site.urls),
    path('api/', include(router.urls)),
    path('inventory/', include('apps.inventory.urls', namespace='inventory')),
    path('sales/', include('apps.sales.urls', namespace='sales')),
    path('finance/', include('apps.finance.urls', namespace='finance')),
    path('hr/', include('apps.hr.urls', namespace='hr')),
    path('crm/', include('apps.crm.urls', namespace='crm')),
    path('', include('apps.core.urls')),
    path('', include('apps.users.urls')),
    # API Documentation
    path('api/schema/', SpectacularAPIView.as_view(), name='schema'),
    path('api/docs/', SpectacularSwaggerView.as_view(url_name='schema'), name='swagger-ui'),
]

from django.conf import settings
from django.conf.urls.static import static

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
