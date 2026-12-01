from django.db.models.signals import post_save, pre_delete
from django.dispatch import receiver

from .models import ActivePatient, Invoice, PatientNote, TreatmentSession
from .vercel_push import push, schedule_invoice_push


@receiver(pre_delete, sender=ActivePatient)
def on_active_patient_deleted(sender, instance, **kwargs):
    PatientNote.objects.filter(
        active_patient_id=instance.pk, patient_no__isnull=True,
    ).delete()


@receiver(post_save, sender=ActivePatient)
def on_active_patient_created(sender, instance, created, **kwargs):
    if not created:
        return

    if instance.patient_no_id and instance.patient_no:
        patient_name = instance.patient_no.name
        patient_no   = instance.patient_no.patient_no
    else:
        patient_name = instance.guest_name or 'Guest'
        patient_no   = None

    push(
        event_type   = 'checkin',
        patient_name = patient_name,
        patient_no   = patient_no,
        payload      = {},
    )


@receiver(post_save, sender=TreatmentSession)
def on_treatment_session_created(sender, instance, created, **kwargs):
    if not created:
        return

    if instance.patient_no_id and instance.patient_no:
        patient_name = instance.patient_no.name
        patient_no   = instance.patient_no.patient_no
    elif instance.active_patient_id and instance.active_patient:
        ap = instance.active_patient
        patient_name = (
            ap.patient_no.name if ap.patient_no_id and ap.patient_no
            else ap.guest_name or 'Guest'
        )
        patient_no = ap.patient_no.patient_no if ap.patient_no_id and ap.patient_no else None
    else:
        patient_name = 'Guest'
        patient_no   = None

    push(
        event_type   = 'in_treatment',
        patient_name = patient_name,
        patient_no   = patient_no,
        payload      = {},
    )


@receiver(post_save, sender=Invoice)
def on_invoice_created(sender, instance, created, raw=False, **kwargs):
    # Deferred to commit: the lines and split tenders are inserted after the
    # Invoice row, so they are not visible yet. See vercel_push.
    if created and not raw:
        schedule_invoice_push(instance.pk)
