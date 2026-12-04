from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('petkit', '0001_initial'),
    ]

    operations = [
        migrations.AddField(
            model_name='devicegate',
            name='last_portions',
            field=models.PositiveSmallIntegerField(null=True),
        ),
    ]
