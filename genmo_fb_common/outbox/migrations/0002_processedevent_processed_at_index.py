from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [("gfc_outbox", "0001_initial")]

    operations = [
        migrations.AddIndex(
            model_name="processedevent",
            index=models.Index(fields=["processed_at"], name="gfc_processed_at"),
        ),
    ]
