from django.urls import path, include
from rest_framework.routers import DefaultRouter
from . import views
from .sales_items_report import (SalesItemsReportView, SalesItemsReportExportView,
                                 DeliveryItemsReportView, DeliveryItemsReportExportView)

app_name = 'sales'

router = DefaultRouter()
# Register any sales viewsets here if not already registered in main urls
# But usually we keep APIs in main urls for simplicity, or here if we want modularity.
# The user's initial state showed sales viewsets in sms_project/urls.py
# So here we just add the template views.

urlpatterns = [
    path('pos/', views.POSView.as_view(), name='pos'),
    path('history/', views.SaleListView.as_view(), name='sale_list'),
    path('credit/', views.CreditSaleListView.as_view(), name='credit_sales'),
    path('payments-report/', views.PaymentsReportView.as_view(), name='payments_report'),
    path('recent/', views.RecentSaleListView.as_view(), name='recent_sales'),
    path('customers/', views.CustomerListView.as_view(), name='customers_list'),
    path('customers/create/', views.CustomerCreateView.as_view(), name='customer_create'),
    path('customers/import/', views.CustomerImportView.as_view(), name='customer_import'),
    path('customers/template/', views.download_customer_template, name='download_customer_template'),
    path('orders/', views.OrderManagementView.as_view(), name='order_management'),
    path('dispatch/', views.DispatchDashboardView.as_view(), name='dispatch_dashboard'),
    path('vehicles/', views.VehicleManagementView.as_view(), name='vehicle_list'),
    path('reports/sales-by-item/', SalesItemsReportView.as_view(), name='sales_items_report'),
    path('reports/sales-by-item/export/', SalesItemsReportExportView.as_view(), name='sales_items_export'),
    path('reports/delivery-by-item/', DeliveryItemsReportView.as_view(), name='delivery_items_report'),
    path('reports/delivery-by-item/export/', DeliveryItemsReportExportView.as_view(), name='delivery_items_export'),
    path('reports/commissions/', views.CommissionReportView.as_view(), name='commission_report'),
    
    path('quotations/', views.QuotationListView.as_view(), name='quotation_list'),
    path('quotations/create/', views.QuotationCreateView.as_view(), name='quotation_create'),

    path('returns/', views.SalesReturnListView.as_view(), name='sales_return_list'),
    path('returns/new/', views.SalesReturnCreateView.as_view(), name='sales_return_new'),
    path('returns/<int:pk>/', views.SalesReturnDetailView.as_view(), name='sales_return_detail'),
]

