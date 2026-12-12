from werkzeug.middleware.dispatcher import DispatcherMiddleware
from Razorpay.payment import app as razorpay
from Paypal.paypal_payments import app as paypal
application = DispatcherMiddleware({ "/razorpay": razorpay, "/paypal": paypal,})
