from werkzeug.middleware.dispatcher import DispatcherMiddleware
from login import app as login
from campaign import app as campaign
from Instagram.Login import app as instagram
from youtube.login import app as youtube
from Gmail.APP2 import app as gmail
from Drive.dep import app as drive
# from X.login import app as x
# from Whatsapp.login import app as whatsapp
# from threads.login import app as threads
# from pinterst.login import app as pinterest

application = DispatcherMiddleware(login, {
    "/campaign": campaign,
    "/instagram": instagram,
    "/youtube": youtube,
    "/gmail": gmail,
    "/drive": drive,
    # "/x": x,
    # "/whatsapp": whatsapp,
    # "/threads": threads,
    # "/pinterest": pinterest,
})
