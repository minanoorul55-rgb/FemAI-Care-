
self.addEventListener("push", function(event) {
    let data = {
        title: "FemAI 💜",
        body: "You have a new reminder."
    };

    if (event.data) {
        try {
            data = event.data.json();
        } catch (error) {
            data.body = event.data.text();
        }
    }

    const options = {
        body: data.body,
        icon: "/static/femai-icon.png",
        badge: "/static/femai-icon.png",
        data: {
            url: data.url || "/dashboard"
        }
    };

    event.waitUntil(
        self.registration.showNotification(data.title, options)
    );
});

self.addEventListener("notificationclick", function(event) {
    event.notification.close();

    const targetUrl = event.notification.data.url || "/dashboard";

    event.waitUntil(
        clients.openWindow(targetUrl)
    );
});
