from django.db.models.signals import post_delete, post_save, pre_delete
from django.dispatch import receiver

from .models import ActivePatient, Invoice, PatientNote, TreatmentSession
from .vercel_push import (
    checkin_event, push_event, schedule_invoice_push, treatment_event,
)


@receiver(pre_delete, sender=ActivePatient)
def on_active_patient_deleted(sender, instance, **kwargs):
    PatientNote.objects.filter(
        active_patient_id=instance.pk, patient_no__isnull=True,
    ).delete()


@receiver(post_delete, sender=ActivePatient)
def on_active_patient_closed(sender, instance, **kwargs):
    # A visit closes by being deleted. Record why and tell the dashboard, or a
    # dismissed patient stays "in treatment" there — services/visit_closure.py.
    from .services.visit_closure import record_closure
    record_closure(instance)


@receiver(post_save, sender=ActivePatient)
def on_active_patient_created(sender, instance, created, **kwargs):
    if created:
        push_event(checkin_event(instance))


@receiver(post_save, sender=TreatmentSession)
def on_treatment_session_created(sender, instance, created, **kwargs):
    if created:
        push_event(treatment_event(instance))


@receiver(post_save, sender=Invoice)
def on_invoice_created(sender, instance, created, raw=False, **kwargs):
    # Deferred to commit: the lines and split tenders are inserted after the
    # Invoice row, so they are not visible yet. See vercel_push.
    if created and not raw:
        schedule_invoice_push(instance.pk)
