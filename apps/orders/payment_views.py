import stripe
import requests
import base64
import json
from datetime import datetime
from decimal import Decimal

from django.shortcuts import get_object_or_404
from django.conf import settings
from django.http import JsonResponse, HttpResponse
from django.views.decorators.csrf import csrf_exempt

from rest_framework import permissions
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from .models import Order

# --------------------------------------------------------------------------
# STRIPE PAYMENT VIEWS
# --------------------------------------------------------------------------

@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def create_checkout_session_view(request, order_id):
    """
    Creates a Stripe Checkout session for a given order.
    """
    order = get_object_or_404(Order, order_id=order_id, user=request.user, status=Order.OrderStatus.PENDING)
    
    stripe.api_key = settings.STRIPE_SECRET_KEY
    
    try:
        checkout_session = stripe.checkout.Session.create(
            payment_method_types=['card'],
            line_items=[{
                'price_data': {
                    'currency': 'kes',
                    'product_data': {
                        'name': f'Order {order.order_id}',
                    },
                    'unit_amount': int(order.final_price * 100),  # Stripe expects amount in cents
                },
                'quantity': 1,
            }],
            mode='payment',
            success_url=settings.FRONTEND_URL + '/payment/success/',
            cancel_url=settings.FRONTEND_URL + '/payment/cancelled/',
            client_reference_id=order.order_id
        )
        
        # Save the session ID to the order
        order.stripe_checkout_session_id = checkout_session.id
        order.save()
        
        return Response({'sessionId': checkout_session.id})
    except Exception as e:
        return Response({'error': str(e)}, status=400)

@csrf_exempt
def stripe_webhook_view(request):
    """
    Stripe webhook view to handle payment confirmation events.
    This view is called by Stripe's servers, not by the user.
    """
    payload = request.body
    sig_header = request.META.get('HTTP_STRIPE_SIGNATURE')
    endpoint_secret = settings.STRIPE_WEBHOOK_SECRET
    event = None

    try:
        event = stripe.Webhook.construct_event(
            payload, sig_header, endpoint_secret
        )
    except ValueError:
        # Invalid payload
        return HttpResponse(status=400)
    except stripe.error.SignatureVerificationError:
        # Invalid signature
        return HttpResponse(status=400)

    # Handle the event
    if event['type'] == 'checkout.session.completed':
        session = event['data']['object']
        
        try:
            # Find the order using the session ID we saved earlier
            order = Order.objects.get(stripe_checkout_session_id=session.id)
        except Order.DoesNotExist:
            return HttpResponse(status=404)
        
        # Fulfill the purchase
        if order.status == Order.OrderStatus.PENDING:
            order.status = Order.OrderStatus.PROCESSING
            order.payment_method = Order.PaymentMethod.STRIPE
            order.save()
            
            # (Optional: Trigger notifications to user and seller here)

    return HttpResponse(status=200)

# --------------------------------------------------------------------------
# M-PESA PAYMENT VIEWS
# --------------------------------------------------------------------------

def get_mpesa_access_token():
    """
    Get an M-Pesa access token from the Safaricom API.
    """
    consumer_key = settings.MPESA_CONSUMER_KEY
    consumer_secret = settings.MPESA_CONSUMER_SECRET
    api_url = f"{settings.MPESA_API_URL}/oauth/v1/generate?grant_type=client_credentials"
    
    auth_string = f"{consumer_key}:{consumer_secret}"
    auth_bytes = auth_string.encode('ascii')
    auth_base64 = base64.b64encode(auth_bytes).decode('ascii')
    
    headers = {"Authorization": f"Basic {auth_base64}"}
    
    try:
        response = requests.get(api_url, headers=headers, timeout=10)
        response.raise_for_status()
        result = response.json()
        return result.get('access_token')
    except requests.exceptions.RequestException as e:
        # Log this error
        print(f"Error getting M-Pesa token: {e}")
        return None

@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def initiate_mpesa_payment_view(request, order_id):
    """
    Initiates an M-Pesa STK push for a given order.
    """
    order = get_object_or_404(Order, order_id=order_id, user=request.user, status=Order.OrderStatus.PENDING)
    phone_number = request.data.get('phone_number')

    if not phone_number:
        return JsonResponse({'error': 'Phone number is required.'}, status=400)

    if phone_number.startswith('0'):
        phone_number = '254' + phone_number[1:]
    elif not phone_number.startswith('254'):
        return JsonResponse({'error': 'Invalid phone number format. Must be 07... or 254...'}, status=400)

    access_token = get_mpesa_access_token()
    if not access_token:
        return JsonResponse({'error': 'Could not authenticate with M-Pesa. Please try again later.'}, status=503)

    api_url = f"{settings.MPESA_API_URL}/mpesa/stkpush/v1/processrequest"
    headers = {"Authorization": f"Bearer {access_token}"}
    
    timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
    password_string = f"{settings.MPESA_BUSINESS_SHORTCODE}{settings.MPESA_PASSKEY}{timestamp}"
    password_bytes = password_string.encode('ascii')
    password_base64 = base64.b64encode(password_bytes).decode('ascii')

    payload = {
        "BusinessShortCode": settings.MPESA_BUSINESS_SHORTCODE,
        "Password": password_base64,
        "Timestamp": timestamp,
        "TransactionType": "CustomerPayBillOnline",
        "Amount": int(Decimal(order.final_price).quantize(Decimal('1.00'))),
        "PartyA": phone_number,
        "PartyB": settings.MPESA_BUSINESS_SHORTCODE,
        "PhoneNumber": phone_number,
        "CallBackURL": "https://your-public-ngrok-url.com/api/payment-webhook/mpesa/", # MUST be a live HTTPS URL
        "AccountReference": order.order_id,
        "TransactionDesc": f"Payment for Order {order.order_id}"
    }

    try:
        response = requests.post(api_url, json=payload, headers=headers, timeout=10)
        response.raise_for_status()
        result = response.json()

        if result.get('ResponseCode') == '0':
            order.mpesa_checkout_request_id = result['CheckoutRequestID']
            order.save()
        
        return JsonResponse(result)
    except requests.exceptions.RequestException as e:
        return JsonResponse({'error': f'Error initiating payment: {e}'}, status=500)

@csrf_exempt
def mpesa_webhook_view(request):
    """
    M-Pesa webhook view to handle the STK push callback.
    This view is called by Safaricom's servers.
    """
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return HttpResponse(status=400)

    stk_callback = data.get('Body', {}).get('stkCallback', {})
    if not stk_callback:
        return HttpResponse(status=400)

    result_code = stk_callback.get('ResultCode')
    checkout_request_id = stk_callback.get('CheckoutRequestID')

    if result_code == 0:
        # --- Payment was successful ---
        try:
            order = Order.objects.get(mpesa_checkout_request_id=checkout_request_id)
        except Order.DoesNotExist:
            return HttpResponse(status=404)

        callback_metadata = stk_callback.get('CallbackMetadata', {}).get('Item', [])
        mpesa_receipt = None
        for item in callback_metadata:
            if item.get('Name') == 'MpesaReceiptNumber':
                mpesa_receipt = item.get('Value')
                break

        if order.status == Order.OrderStatus.PENDING:
            order.status = Order.OrderStatus.PROCESSING
            order.payment_method = Order.PaymentMethod.MPESA
            order.mpesa_receipt_number = mpesa_receipt
            order.save()
            
            # (Optional: Trigger notifications here)

    else:
        # --- Payment failed or was cancelled ---
        try:
            order = Order.objects.get(mpesa_checkout_request_id=checkout_request_id)
            print(f"M-Pesa payment failed for Order {order.order_id} with code: {result_code}")
        except Order.DoesNotExist:
            pass 

    # Respond to Safaricom
    response_data = {"ResultCode": 0, "ResultDesc": "Accepted"}
    return JsonResponse(response_data)