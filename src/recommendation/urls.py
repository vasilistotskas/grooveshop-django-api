from django.urls import path

from recommendation.views import recommendation_event, recommendations

urlpatterns = [
    path("recommendations", recommendations, name="recommendation-list"),
    path(
        "recommendations/events",
        recommendation_event,
        name="recommendation-event",
    ),
]
