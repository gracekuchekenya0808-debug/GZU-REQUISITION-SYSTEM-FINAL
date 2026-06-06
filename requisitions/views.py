from statsmodels.tsa.arima.model import ARIMA
import pandas as pd
from .models import Requisition, RequisitionItem, Item, Profile, Notification, Approval, Fulfillment
from django.core.mail import send_mail
from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.db.models import Count, F, Sum
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.decorators.cache import never_cache
from datetime import timedelta
import csv
from io import BytesIO
from .forms import RequisitionForm, RequisitionItemFormSet, StockForm
from .analytics import prepare_monthly_series, train_arima_model

WEEKLY_REQUISITION_LIMIT = 10

try:
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
except ImportError:
    matplotlib = None
    plt = None
def send_requisition_email(subject, message, recipients):
    """
    Helper function to send emails safely.
    """
    if not recipients:
        return

    try:
        send_mail(
            subject=subject,
            message=message,
            from_email=settings.EMAIL_HOST_USER,
            recipient_list=recipients,
            fail_silently=False,
        )
    except Exception as e:
        print(f"Email sending failed: {e}")


def send_request_status_email(req, status_label, extra_details=None):
    """Send a status update email to the requisition requester."""
    if not req.requester or not req.requester.email:
        return

    subject = f"Requisition #{req.id} status update: {status_label}"
    message = (
        f"Hello {req.requester.get_full_name() or req.requester.username},\n\n"
        f"Your requisition #{req.id} is now: {status_label}.\n\n"
        f"Department: {req.department}\n"
        f"Requested on: {req.request_date}\n"
    )
    if extra_details:
        message += f"{extra_details}\n\n"

    message += (
        "You can log in to the system to view the full requisition details.\n\n"
        "Thank you."
    )

    send_requisition_email(subject, message, [req.requester.email])

def is_admin_or_head(user):
    return is_effective_admin(user) or is_hod(user)


def is_hod(user):
    profile = getattr(user, 'profile', None)
    return bool(profile and profile.role == 'head' and profile.department)


def is_effective_admin(user):
    # HOD accounts must stay department-scoped even if is_staff=True.
    return user.is_staff and not is_hod(user)


def admin_can_view_requisition(req):
    # Admins may only see requisitions once the HOD has acted on them.
    return req.status != 'pending_hod'


def get_weekly_request_count(user):
    """Count non-deleted requisitions created by user in the last 7 days."""
    seven_days_ago = timezone.now() - timedelta(days=7)
    return Requisition.objects.filter(
        requester=user,
        created__gte=seven_days_ago
    ).exclude(status='deleted').count()


def restore_requisition_stock(req):
    if not req.stock_deducted:
        return

    for req_item in req.items.select_related('item'):
        item = req_item.item
        item.stock += req_item.quantity
        item.save(update_fields=['stock'])

    req.stock_deducted = False


@login_required
def requisition_create(request):
    # ENSURE USER HAS A PROFILE AND DEPARTMENT
    profile = getattr(request.user, 'profile', None)
    if not profile or not profile.department:
        messages.error(request, "Your profile is not properly configured. Please contact an administrator to assign a department to your account.")
        return redirect('user_home')

    if request.method == 'POST':
        form = RequisitionForm(request.POST)
        formset = RequisitionItemFormSet(request.POST)

        if form.is_valid() and formset.is_valid():
            # CHECK WEEKLY REQUEST LIMIT
            weekly_count = get_weekly_request_count(request.user)
            if weekly_count >= WEEKLY_REQUISITION_LIMIT:
                messages.error(
                    request,
                    f"You have reached the maximum of {WEEKLY_REQUISITION_LIMIT} requisition requests per week. "
                    f"You currently have {weekly_count} active requests. Please try again next week."
                )
                return redirect('requisition_create')

            requested_by_item = {}

            for item_form in formset:
                if not item_form.cleaned_data or item_form.cleaned_data.get('DELETE'):
                    continue

                item = item_form.cleaned_data['item']
                quantity = item_form.cleaned_data['quantity']
                requested_by_item[item.id] = requested_by_item.get(item.id, 0) + quantity

            if not requested_by_item:
                messages.error(request, "Add at least one item before submitting the requisition.")
                return redirect('requisition_create')

            for item_id, requested_quantity in requested_by_item.items():
                item = Item.objects.get(id=item_id)
                if requested_quantity > item.stock:
                    messages.error(
                        request,
                        f"Not enough stock for {item.name}. Available: {item.stock}, requested: {requested_quantity}."
                    )
                    return redirect('requisition_create')

            with transaction.atomic():
                requisition = form.save(commit=False)
                requisition.requester = request.user
                requisition.department = request.user.profile.department
                requisition.status = 'pending_hod'
                requisition.save()

                for item_form in formset:
                    if not item_form.cleaned_data or item_form.cleaned_data.get('DELETE'):
                        continue

                    item_instance = item_form.save(commit=False)
                    item_instance.requisition = requisition
                    item_instance.save()
            
            send_request_status_email(
                requisition,
                requisition.get_status_display(),
                extra_details="Your requisition has been submitted successfully and is pending HOD approval."
            )

            messages.success(request, "Requisition created successfully!")
            
            return redirect('requisition_list')

    else:
        form = RequisitionForm()
        formset = RequisitionItemFormSet(queryset=RequisitionItem.objects.none())

    # Display current weekly request count
    weekly_count = get_weekly_request_count(request.user)
    requests_remaining = max(0, WEEKLY_REQUISITION_LIMIT - weekly_count)

    return render(request, 'requisitions/requisition_form.html', {
        'form': form,
        'formset': formset,
        'weekly_count': weekly_count,
        'requests_remaining': requests_remaining,
        'weekly_limit': WEEKLY_REQUISITION_LIMIT,
    })


@login_required
@never_cache
def requisition_detail(request, pk):
    req = get_object_or_404(Requisition, pk=pk)
    user = request.user
    profile = getattr(user, 'profile', None)

    # Permission check (check profile role FIRST):
    # - HOD can view only their department's
    # - Regular user can view only their own
    # - Admin can view any
    if not (
        (profile and profile.role == 'head' and profile.department == req.department) or
        user == req.requester or
        (is_effective_admin(user) and admin_can_view_requisition(req))
    ):
        messages.error(request, "You do not have permission to view this requisition.")
        return redirect('requisition_list')

    context = {
        'req': req,
        'can_hod_process': bool(profile and profile.role == 'head' and profile.department == req.department and req.status == 'pending_hod'),
        'can_admin_process': bool(is_effective_admin(user) and req.status == 'hod_approved'),
        'can_fulfill': bool(
            req.status == 'admin_approved' and (
                is_effective_admin(user) or
                (profile and profile.role == 'head' and profile.department == req.department)
            )
        ),
        'can_delete': bool(
            req.can_be_deleted and (
                is_effective_admin(user) or
                (profile and profile.role == 'head' and profile.department == req.department)
            )
        ),
    }

    return render(request,'requisitions/requisition_detail.html', context)
# Removed duplicate dashboard function above


@login_required
@require_POST
def requisition_approve(request, pk):

    req = get_object_or_404(Requisition, pk=pk)

    profile = getattr(request.user, 'profile', None)

    # Permission Check
    if not (
        (profile and profile.role == 'head' and profile.department == req.department)
        or is_effective_admin(request.user)
    ):
        messages.error(request, "You are not allowed to process this requisition.")
        return redirect('requisition_list')

    action = request.POST.get('action')

    comment = request.POST.get('comment', '')

    # =====================================
    # HOD APPROVAL STAGE
    # =====================================

    if profile and profile.role == 'head':

        # Prevent double processing
        if req.status != 'pending_hod':
            messages.warning(request, "This requisition was already processed.")
            return redirect('requisition_detail', pk=pk)

        # ---------------------
        # HOD APPROVES
        # ---------------------
        if action == 'approve':

                req.status = 'hod_approved'

                req.hod_approved_by = request.user

                req.hod_approval_date = timezone.now()

                req.save()

                Approval.objects.update_or_create(
                    requisition=req,
                    defaults={
                        'approver': request.user,
                        'approved': True,
                        'comment': comment
                    }
                )

                send_request_status_email(
                    req,
                    req.get_status_display(),
                    extra_details="Your requisition has been approved by the HOD and is awaiting admin approval."
                )

                messages.success(
                    request,
                    "Requisition approved and sent to admin."
                )
        # HOD REJECTS
        # ---------------------
        elif action == 'reject':

            with transaction.atomic():
                restore_requisition_stock(req)
                req.status = 'hod_rejected'

                req.hod_approved_by = request.user

                req.hod_approval_date = timezone.now()

                req.save()

            Approval.objects.update_or_create(
                requisition=req,
                defaults={
                    'approver': request.user,
                    'approved': False,
                    'comment': comment
                }
            )

            send_request_status_email(
                req,
                req.get_status_display(),
                extra_details="Your requisition has been rejected by the HOD. Please contact your department head for more information."
            )

            messages.success(request, "Requisition rejected by HOD.")

        else:
            messages.error(request, "Invalid action.")

        return redirect('requisition_detail', pk=pk)

    # =====================================
    # ADMIN APPROVAL STAGE
    # =====================================

    elif is_effective_admin(request.user):

        # Admin only handles HOD approved requisitions
        if req.status != 'hod_approved':
            messages.warning(
                request,
                "Only HOD approved requisitions can be processed by admin."
            )
            return redirect('requisition_detail', pk=pk)

        # ---------------------
        # ADMIN APPROVES
        # ---------------------
        if action == 'approve':

            low_stock_items = []
            req_items = list(req.items.select_related('item'))

            if not req.stock_deducted:
                for req_item in req_items:

                    item = req_item.item

                    # Check stock
                    if req_item.quantity > item.stock:

                        messages.error(
                            request,
                            f"Not enough stock for {item.name}. "
                            f"Available: {item.stock}"
                        )

                        return redirect('requisition_detail', pk=req.id)

            with transaction.atomic():
                if not req.stock_deducted:
                    for req_item in req_items:
                        item = req_item.item

                        # Deduct stock
                        item.stock -= req_item.quantity

                        item.save()

                        # Check low stock
                        if item.stock <= item.reorder_level:
                            low_stock_items.append(item)

                req.status = 'admin_approved'
                req.stock_deducted = True

                req.admin_approved_by = request.user

                req.admin_approval_date = timezone.now()

                req.save()

            Approval.objects.update_or_create(
                requisition=req,
                defaults={
                    'approver': request.user,
                    'approved': True,
                    'comment': comment
                }
            )

            send_request_status_email(
                req,
                req.get_status_display(),
                extra_details="Your requisition has been approved by admin."
            )

            messages.success(
                request,
                "Requisition fully approved by admin."
            )

            for item in low_stock_items:

                hods = Profile.objects.filter(
                    role='head',
                    department=req.department
                )

                for hod in hods:

                    Notification.objects.create(
                        user=hod.user,
                        message=f"Low stock alert: {item.name} has only {item.stock} left."
                    )

        # ---------------------
        # ADMIN REJECTS
        # ---------------------
        elif action == 'reject':

            with transaction.atomic():
                restore_requisition_stock(req)
                req.status = 'admin_rejected'

                req.admin_approved_by = request.user

                req.admin_approval_date = timezone.now()

                req.save()

            Approval.objects.update_or_create(
                requisition=req,
                defaults={
                    'approver': request.user,
                    'approved': False,
                    'comment': comment
                }
            )

            send_request_status_email(
                req,
                req.get_status_display(),
                extra_details="Your requisition has been rejected by admin. Please contact an administrator for more information."
            )

            messages.success(
                request,
                "Requisition rejected by admin."
            )

        else:
            messages.error(request, "Invalid action.")

        return redirect('requisition_detail', pk=pk)

@login_required
@require_POST
def requisition_fulfill(request, pk):
    req = get_object_or_404(Requisition, pk=pk)

    # Permission: Only HOD of SAME department OR Admin (check HOD first)
    profile = getattr(request.user, 'profile', None)
    if not (
        (profile and profile.role == 'head' and profile.department == req.department) or
        is_effective_admin(request.user)
    ):
        messages.error(request, "You are not allowed to fulfill this requisition.")
        return redirect('requisition_list')

    if req.status != 'admin_approved':
        messages.warning(request, "Only admin approved requisitions can be marked fulfilled.")
        return redirect('requisition_detail', pk=pk)

    req.status = 'fulfilled'
    req.save()
    Fulfillment.objects.update_or_create(
        requisition=req,
        defaults={'fulfilled_by': request.user}
    )
    messages.success(request, "Requisition marked as fulfilled.")
    return redirect('requisition_detail', pk=pk)

@login_required
@require_POST
def delete_requisition(request, pk):
    req = get_object_or_404(Requisition, pk=pk)

    # Permission: Only HOD of SAME department OR Admin (check HOD first)
    profile = getattr(request.user, 'profile', None)
    if not (
        (profile and profile.role == 'head' and profile.department == req.department) or
        is_effective_admin(request.user)
    ):
        messages.error(request, "You do not have permission to delete this requisition.")
        return redirect('requisition_list')

    # Cannot delete after approval or fulfillment.
    if req.status in ['hod_approved', 'admin_approved', 'fulfilled']:
        messages.error(request, "Approved requisitions cannot be deleted.")
        return redirect('requisition_detail', pk=pk)

    # Soft delete instead of hard delete
    restore_requisition_stock(req)
    req.status = 'deleted'
    req.deleted_by = request.user
    req.deleted_at = timezone.now()
    req.save()

    # Create a notification for the requester
    Notification.objects.create(
        user=req.requester,
        message=f"Your requisition #{req.id} from {req.created.date()} was deleted by admin."
    )

    messages.success(request, f"Requisition #{req.id} has been deleted.")
    return redirect('requisition_list')

@login_required
@never_cache
def requisition_list(request):
    user = request.user
    profile = getattr(user, 'profile', None)

    # Get filter from URL (e.g. ?status=pending_hod)
    status_filter = request.GET.get('status')

    # HOD always remains department-scoped.
    if profile and profile.role == 'head' and profile.department:
        qs = Requisition.objects.filter(
            department=profile.department
        ).exclude(status='deleted').order_by('-created')

    # Effective admin sees all requisitions once HOD has acted on them.
    elif is_effective_admin(user):
        qs = Requisition.objects.exclude(status__in=['deleted', 'pending_hod']).order_by('-created')

    # Normal user -> only their own (excluding deleted)
    elif profile:
        qs = Requisition.objects.filter(
            requester=user
        ).exclude(status='deleted').order_by('-created')

    # Fallback (no profile)
    else:
        qs = Requisition.objects.none()

    # Apply status filter AFTER role filtering
    if status_filter == 'rejected':
        qs = qs.filter(status__in=['hod_rejected', 'admin_rejected'])
    elif status_filter:
        qs = qs.filter(status=status_filter)

    status_tabs = [
        ('', 'All'),
        ('pending_hod', 'Pending HOD'),
        ('hod_approved', 'Awaiting Admin'),
        ('admin_approved', 'Approved'),
        ('fulfilled', 'Fulfilled'),
        ('rejected', 'Rejected'),
    ]

    return render(
        request,
        'requisitions/requisition_list.html',
        {
            'requisitions': qs,
            'current_status': status_filter,
            'status_tabs': status_tabs,
        }
    )
@login_required
def dashboard_data(request):
    # Example: monthly counts of requests per item for past 12 months
    from django.db.models import Count
    # Build time series: aggregate RequisitionItem by month
    q = RequisitionItem.objects.select_related('requisition','item').all()
    rows = []
    for ri in q:
        rows.append({'item': ri.item.name, 'date': ri.requisition.request_date, 'quantity': ri.quantity})
    if not rows:
        return JsonResponse({'labels': [], 'datasets': []})
    df = pd.DataFrame(rows)
    df['month'] = pd.to_datetime(df['date']).dt.to_period('M').dt.to_timestamp()
    monthly = df.groupby(['month','item'])['quantity'].sum().reset_index()
    # pick top 5 items overall
    top_items = monthly.groupby('item')['quantity'].sum().nlargest(5).index.tolist()
    labels = sorted(monthly['month'].drop_duplicates().dt.strftime('%Y-%m'))
    datasets = []
    for item in top_items:
        series = monthly[monthly['item']==item].set_index('month').reindex(
            pd.to_datetime(labels).to_period('M').to_timestamp(), fill_value=0
        )['quantity'].tolist()
        datasets.append({'label': item, 'data': series})
    return JsonResponse({'labels': labels, 'datasets': datasets})

@login_required
def demand_chart_image(request):
    # Render demand chart as PNG image (server-side)
    if plt is None:
        return HttpResponse("Matplotlib is not installed on this server.", status=503)
    try:
        
        # Get the data
        q = RequisitionItem.objects.select_related('requisition','item').all()
        rows = []
        for ri in q:
            rows.append({'item': ri.item.name, 'date': ri.requisition.request_date, 'quantity': ri.quantity})
        
        if not rows:
            # Return a simple placeholder image
            plt.figure(figsize=(10, 6))
            plt.text(0.5, 0.5, 'No data available for chart', ha='center', va='center', fontsize=14)
            plt.axis('off')
            buffer = BytesIO()
            plt.savefig(buffer, format='png')
            buffer.seek(0)
            plt.close()
            return HttpResponse(buffer.getvalue(), content_type="image/png")
        
        df = pd.DataFrame(rows)
        df['month'] = pd.to_datetime(df['date']).dt.to_period('M').dt.to_timestamp()
        monthly = df.groupby(['month','item'])['quantity'].sum().reset_index()
        
        # Pick top 5 items
        top_items = monthly.groupby('item')['quantity'].sum().nlargest(5).index.tolist()
        labels = sorted(monthly['month'].drop_duplicates().dt.strftime('%Y-%m'))
        
        # Use timestamp index for reindexing without .dt on PeriodIndex
        label_index = pd.to_datetime(labels).to_period('M').to_timestamp()
        
        plt.figure(figsize=(10, 6))
        for item in top_items:
            series = monthly[monthly['item']==item].set_index('month').reindex(
                label_index, fill_value=0
            )['quantity'].tolist()
            plt.plot(labels, series, marker='o', label=item)
        
        plt.title('Item Demand Trends')
        plt.xlabel('Month')
        plt.ylabel('Quantity')
        plt.legend(loc='best')
        plt.grid(True, alpha=0.3)
        plt.xticks(rotation=45)
        plt.tight_layout()
        
        # Save to buffer
        buffer = BytesIO()
        plt.savefig(buffer, format='png')
        buffer.seek(0)
        plt.close()
        
        return HttpResponse(buffer.getvalue(), content_type="image/png")
    except Exception as e:
        # Return error image
        plt.figure(figsize=(10, 6))
        plt.text(0.5, 0.5, f'Error generating chart: {str(e)}', ha='center', va='center', fontsize=12)
        plt.axis('off')
        buffer = BytesIO()
        plt.savefig(buffer, format='png')
        buffer.seek(0)
        plt.close()
        return HttpResponse(buffer.getvalue(), content_type="image/png")


@login_required
def low_stock_items(request):
    profile = getattr(request.user, 'profile', None)
    if not (is_effective_admin(request.user) or (profile and profile.role == 'head')):
        raise PermissionDenied

    low_stock = Item.objects.filter(stock__lte=F('reorder_level'))

    return render(request,
        "requisitions/low_stock.html",
        {"items": low_stock}
    )



@login_required
@never_cache
def dashboard(request):

    profile = getattr(request.user, 'profile', None)

    # ---------- COUNTS ----------
    if profile and profile.role == 'head':

        qs = Requisition.objects.filter(
            department=profile.department
        )

    elif is_effective_admin(request.user):

        qs = Requisition.objects.all()

    else:
        return redirect('user_home')

    # =========================
    # UPDATED STATUS COUNTS
    # =========================

    total = qs.count()

    # Waiting for HOD approval
    pending = qs.filter(
        status='pending_hod'
    ).count()

    awaiting_admin = qs.filter(
        status='hod_approved'
    ).count()

    # Fully approved by admin
    approved = qs.filter(
        status='admin_approved'
    ).count()

    fulfilled = qs.filter(
        status='fulfilled'
    ).count()

    # Rejected by either HOD or Admin
    rejected = qs.filter(
        status__in=['hod_rejected', 'admin_rejected']
    ).count()

    low_stock_count = Item.objects.filter(stock__lte=F('reorder_level')).count()
    # ---------- RENDER ----------
    return render(
        request,
        'requisitions/dashboard.html',
        {
            'total': total,
            'pending': pending,
            'awaiting_admin': awaiting_admin,
            'approved': approved,
            'fulfilled': fulfilled,
            'rejected': rejected,
            'low_stock_count': low_stock_count,
        }
    )

def arima_forecast(request):
    if plt is None:
        return HttpResponse("Matplotlib is not installed on this server.", status=503)

    data = RequisitionItem.objects.values(
        'requisition__request_date',
        'quantity'
    )

    df = pd.DataFrame(data)

    if df.empty:
        return HttpResponse("No data available for forecast.", status=204)

    df['request_date'] = pd.to_datetime(df['requisition__request_date'])
    monthly_data = prepare_monthly_series(df.groupby('request_date')['quantity'].sum())
    history_labels = [date.strftime('%Y-%m') for date in monthly_data.index]

    # Create chart
    plt.figure(figsize=(10, 6))

    # Plot historical data
    plt.plot(history_labels, monthly_data.values, marker='o',
             label='Historical Demand', linewidth=2, color='blue')

    _, forecast_series = train_arima_model(monthly_data)
    forecast = [max(0, int(round(value))) for value in forecast_series.tolist()]
    forecast_labels = [date.strftime('%Y-%m') for date in forecast_series.index]

    # Plot forecast (next 3 months)
    plt.plot(forecast_labels, forecast, marker='s', linestyle='--',
             label='Predicted Demand', linewidth=2, color='red')

    plt.title('AI Requisition Demand Forecast')
    plt.xlabel('Month')
    plt.ylabel('Quantity')
    plt.legend(loc='best')
    plt.grid(True, alpha=0.3)
    plt.tight_layout()

    # Save to buffer and return PNG
    buffer = BytesIO()
    plt.savefig(buffer, format='png')
    buffer.seek(0)
    plt.close()

    return HttpResponse(buffer.getvalue(), content_type="image/png")
@login_required
def user_list(request):
    if not is_effective_admin(request.user):
        raise PermissionDenied
    users = User.objects.select_related('profile', 'profile__department').order_by('-date_joined', 'username')
    return render(request, "requisitions/user_list.html", {"users": users})

# views.py



@login_required
def hod_print_requisitions(request):
    # Check profile role FIRST (before is_staff)
    profile = getattr(request.user, 'profile', None)
    
    # Only HODs or Admins can access
    if not ((profile and profile.role == 'head') or is_effective_admin(request.user)):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied

    # If HOD, show only their department; if admin, show all processed requests.
    if profile and profile.role == 'head':
        requisitions = Requisition.objects.filter(department=profile.department)
    else:
        requisitions = Requisition.objects.exclude(status='pending_hod')

    # Create CSV response
    import csv
    from django.http import HttpResponse

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="requisitions.csv"'

    writer = csv.writer(response)
    writer.writerow(['ID', 'Requester', 'Status', 'Created', 'Department'])

    for r in requisitions:
        writer.writerow([r.id, r.requester.username, r.status, r.created, r.department])

    return response

@login_required
def hod_view_stock(request):
    profile = getattr(request.user, 'profile', None)
    if not (is_effective_admin(request.user) or (profile and profile.role == 'head')):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied

    items = Item.objects.all().order_by('name')
    can_add_stock = is_effective_admin(request.user)

    return render(
        request,
        "requisitions/hod_stock.html",
        {"items": items, "can_add_stock": can_add_stock}
    )

from django.contrib.auth import login
from django.contrib.auth.forms import AuthenticationForm

def login_view(request):
    form = AuthenticationForm(request, data=request.POST or None)

    if request.method == 'POST' and form.is_valid():
        user = form.get_user()
        login(request, user)

        profile = getattr(user, 'profile', None)

        # Role-based redirect
        if profile and profile.role == 'head':
            return redirect('dashboard')
        elif is_effective_admin(user):
            return redirect('dashboard')
        else:
            return redirect('user_home')

    return render(request, 'registration/login.html', {'form': form})

@login_required
def user_home(request):
    requisitions = Requisition.objects.filter(requester=request.user)
    context = {
        'total': requisitions.count(),
        'pending': requisitions.filter(status='pending_hod').count(),
        'approved': requisitions.filter(status__in=['hod_approved', 'admin_approved', 'fulfilled']).count(),
    }
    return render(request, 'requisitions/user_home.html', context)


@login_required
def user_requisition_list(request):
    user = request.user
    qs = Requisition.objects.filter(requester=user).order_by('-created')
    return render(request, 'requisitions/user_requisition_list.html', {'requisitions': qs})

@login_required
def print_requisition(request, pk):
    req = get_object_or_404(Requisition, pk=pk)
    user = request.user
    profile = getattr(user, 'profile', None)

    # Allow owner, HOD from same department, or admin (check HOD first)
    if not (
        (profile and profile.role == 'head' and profile.department == req.department) or
        user == req.requester or
        is_effective_admin(user)
    ):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied

    return render(request, 'requisitions/print_requisitions.html', {'req': req})


# ==============================
# DEPARTMENT USER MANAGEMENT (HOD ONLY)
# ==============================

@login_required
def manage_department_users(request):
    """View for HODs to manage users in their department"""
    profile = getattr(request.user, 'profile', None)
    
    # Only HODs can access this page
    if not (profile and profile.role == 'head' and profile.department):
        messages.error(request, "You do not have permission to manage users.")
        return redirect('dashboard')
    
    department = profile.department
    users_in_dept = User.objects.filter(profile__department=department).select_related('profile')
    
    return render(request, 'requisitions/manage_users.html', {
        'department': department,
        'users': users_in_dept
    })


@login_required
def add_department_user(request):
    """View for HODs to add users to their department"""
    profile = getattr(request.user, 'profile', None)
    
    # Only HODs can access this page
    if not (profile and profile.role == 'head' and profile.department):
        messages.error(request, "You do not have permission to add users.")
        return redirect('dashboard')
    
    department = profile.department
    
    if request.method == 'POST':
        from .forms import UserCreationForm, UserProfileForm
        user_form = UserCreationForm(request.POST)
        
        if user_form.is_valid():
            # Create the user
            user = user_form.save(commit=True)
            
            # Create profile for user
            from .models import Profile
            Profile.objects.get_or_create(
                user=user,
                defaults={
                    'department': department,
                    'role': 'user'  # Default role for new users
                }
            )
            
            messages.success(request, f"User {user.username} has been added to {department.name} department!")
            return redirect('manage_department_users')
        else:
            for field, errors in user_form.errors.items():
                for error in errors:
                    messages.error(request, f"{field}: {error}")
    else:
        from .forms import UserCreationForm
        user_form = UserCreationForm()
    
    return render(request, 'requisitions/add_user.html', {
        'department': department,
        'form': user_form
    })


@login_required
@require_POST
def delete_department_user(request, user_id):
    """View for HODs to delete users from their department"""
    profile = getattr(request.user, 'profile', None)
    user_to_delete = get_object_or_404(User, id=user_id)
    user_profile = getattr(user_to_delete, 'profile', None)
    
    # Only HODs can delete users
    if not (profile and profile.role == 'head' and profile.department):
        messages.error(request, "You do not have permission to delete users.")
        return redirect('dashboard')
    
    # Can only delete users from their own department
    if not user_profile or user_profile.department != profile.department:
        messages.error(request, "You can only delete users from your own department.")
        return redirect('manage_department_users')
    
    # Cannot delete yourself
    if user_to_delete == request.user:
        messages.error(request, "You cannot delete your own account.")
        return redirect('manage_department_users')
    
    # Soft delete: deactivate the user
    username = user_to_delete.username
    user_to_delete.is_active = False
    user_to_delete.save()
    
    messages.success(request, f"User {username} has been deactivated.")
    return redirect('manage_department_users')


@login_required
@require_POST
def activate_department_user(request, user_id):
    """Activate a user in the HOD department user list"""
    profile = getattr(request.user, 'profile', None)
    user_to_activate = get_object_or_404(User, id=user_id)
    user_profile = getattr(user_to_activate, 'profile', None)

    if not (profile and profile.role == 'head' and profile.department):
        messages.error(request, "You do not have permission to activate users.")
        return redirect('dashboard')

    if not user_profile or user_profile.department != profile.department:
        messages.error(request, "You can only activate users from your own department.")
        return redirect('manage_department_users')

    if user_to_activate == request.user:
        messages.error(request, "You cannot change your own account status here.")
        return redirect('manage_department_users')

    user_to_activate.is_active = True
    user_to_activate.save()
    messages.success(request, f"User {user_to_activate.username} has been activated.")
    return redirect('manage_department_users')


@login_required
@require_POST
def activate_user(request, user_id):
    """View for admin to activate users"""
    if not is_effective_admin(request.user):
        raise PermissionDenied
    user_to_activate = get_object_or_404(User, id=user_id)
    
    # Cannot activate yourself if you're already active (but allow if inactive)
    if user_to_activate == request.user and user_to_activate.is_active:
        messages.error(request, "You cannot modify your own active status.")
        return redirect('user_list')
    
    # Activate the user
    username = user_to_activate.username
    user_to_activate.is_active = True
    user_to_activate.save()
    
    messages.success(request, f"User {username} has been activated.")
    return redirect('user_list')


@login_required
@require_POST
def deactivate_user(request, user_id):
    """View for admin to deactivate users"""
    if not is_effective_admin(request.user):
        raise PermissionDenied
    user_to_deactivate = get_object_or_404(User, id=user_id)
    
    # Cannot deactivate yourself
    if user_to_deactivate == request.user:
        messages.error(request, "You cannot deactivate your own account.")
        return redirect('user_list')
    
    # Deactivate the user
    username = user_to_deactivate.username
    user_to_deactivate.is_active = False
    user_to_deactivate.save()
    
    messages.success(request, f"User {username} has been deactivated.")
    return redirect('user_list')


def normalize_item_name(name):
    import re
    return re.sub(r'[^a-z0-9]', '', name.lower())


def find_or_merge_existing_item(name):
    normalized = normalize_item_name(name)
    matches = [item for item in Item.objects.all() if normalize_item_name(item.name) == normalized]
    if not matches:
        return None

    primary = matches[0]
    for duplicate in matches[1:]:
        primary.stock += duplicate.stock
        if not primary.sku and duplicate.sku:
            primary.sku = duplicate.sku
        primary.reorder_level = max(primary.reorder_level, duplicate.reorder_level)
        duplicate.delete()

    primary.save()
    return primary


@login_required
def add_stock(request):
    # Restrict stock creation/update to effective admins only.
    if not is_effective_admin(request.user):
        raise PermissionDenied

    if request.method == 'POST':
        form = StockForm(request.POST)
        if form.is_valid():
            name = form.cleaned_data['name'].strip()
            stock_amount = form.cleaned_data['stock']
            sku = form.cleaned_data['sku']
            reorder_level = form.cleaned_data['reorder_level']

            existing_item = find_or_merge_existing_item(name)

            if existing_item:
                existing_item.stock += stock_amount
                if sku:
                    existing_item.sku = sku
                existing_item.reorder_level = reorder_level
                existing_item.save()
                messages.success(request, f"Stock for '{existing_item.name}' has been updated by {stock_amount} units.")
            else:
                Item.objects.create(
                    name=name,
                    stock=stock_amount,
                    sku=sku,
                    reorder_level=reorder_level
                )
                messages.success(request, f"New stock item '{name}' has been added.")

            return redirect('hod_view_stock')
    else:
        form = StockForm()
    
    return render(request, 'requisitions/add_stock.html', {'form': form })

@login_required
def trends_view(request):
    profile = getattr(request.user, 'profile', None)
    show_department_chart = is_effective_admin(request.user)
    req_items = RequisitionItem.objects.select_related('requisition', 'item')
    if profile and profile.role == 'head' and profile.department:
        req_items = req_items.filter(requisition__department=profile.department)

    rows = []
    for ri in req_items:
        rows.append(
            {
                'item': ri.item.name,
                'department': ri.requisition.department.name if ri.requisition.department else 'No department',
                'date': ri.requisition.request_date,
                'quantity': ri.quantity,
            }
        )

    if not rows:
        return render(
            request,
            'requisitions/trends.html',
            {
                'item_history_labels': [],
                'item_history_datasets': [],
                'forecast_labels': [],
                'item_forecast_datasets': [],
                'show_department_chart': show_department_chart,
                'department_trend_labels': [],
                'department_trend_datasets': [],
            },
        )

    df = pd.DataFrame(rows)
    df['month'] = pd.to_datetime(df['date']).dt.to_period('M').dt.to_timestamp()
    month_index = pd.date_range(df['month'].min(), df['month'].max(), freq='MS')
    item_history_labels = [month.strftime('%Y-%m') for month in month_index]

    item_totals = (
        df.groupby('item')['quantity']
        .sum()
        .sort_values(ascending=False)
    )
    top_items = item_totals.head(5).index.tolist()

    item_history_datasets = []
    item_forecast_datasets = []
    forecast_labels = []

    for item_name in top_items:
        item_df = df[df['item'] == item_name]
        monthly_data = prepare_monthly_series(
            item_df.set_index('month')['quantity']
        ).reindex(month_index, fill_value=0)

        item_history_datasets.append(
            {
                'label': item_name,
                'data': [int(value) for value in monthly_data.tolist()],
            }
        )

        _, forecast_series = train_arima_model(monthly_data)
        forecast_values = [max(0, int(round(value))) for value in forecast_series.tolist()]
        if not forecast_labels:
            forecast_labels = [month.strftime('%Y-%m') for month in forecast_series.index]

        item_forecast_datasets.append(
            {
                'label': item_name,
                'data': forecast_values,
            }
        )

    department_trend_labels = item_history_labels + forecast_labels
    department_trend_datasets = []
    if show_department_chart:
        department_totals = (
            df.groupby('department')['quantity']
            .sum()
            .sort_values(ascending=False)
        )
        top_departments = department_totals.head(6).index.tolist()

        for department_name in top_departments:
            department_df = df[df['department'] == department_name]
            department_monthly = prepare_monthly_series(
                department_df.set_index('month')['quantity']
            ).reindex(month_index, fill_value=0)
            _, department_forecast = train_arima_model(department_monthly)
            department_forecast_values = [
                max(0, int(round(value))) for value in department_forecast.tolist()
            ]

            department_trend_datasets.append(
                {
                    'label': department_name,
                    'data': [int(value) for value in department_monthly.tolist()] + department_forecast_values,
                }
            )

    context = {
        'item_history_labels': item_history_labels,
        'item_history_datasets': item_history_datasets,
        'forecast_labels': forecast_labels,
        'item_forecast_datasets': item_forecast_datasets,
        'show_department_chart': show_department_chart,
        'department_trend_labels': department_trend_labels,
        'department_trend_datasets': department_trend_datasets,
    }

    return render(request, 'requisitions/trends.html', context)

def test_email(request):

    try:

        result = send_mail(
            subject='SMTP Test',
            message='Testing Django Gmail SMTP.',
            from_email=settings.EMAIL_HOST_USER,
            recipient_list=[settings.EMAIL_HOST_USER],
            fail_silently=False,
        )

        return HttpResponse(f"SUCCESS. Emails sent: {result}")

    except Exception as e:

        return HttpResponse(f"ERROR: {str(e)}")
