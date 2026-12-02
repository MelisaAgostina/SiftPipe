#!/bin/sh
set -e

cd /app

echo "setuptools>=68.0.0" > /tmp/overrides.txt
uv pip install -r requirements.txt --override /tmp/overrides.txt

python manage.py migrate

for cmd in seed_base_elements seed_standard_profile seed_viz_essentials_profile \
           seed_publication_ready_profile seed_narrative_standard_profile \
           seed_chart_types seed_example_charts; do
    python manage.py "$cmd"
done

python manage.py shell -c "
import os
from django.contrib.auth import get_user_model
from allauth.account.models import EmailAddress

User = get_user_model()
username = os.environ.get('NAVIQ_USERNAME', 'siftpipe_test')
password = os.environ['NAVIQ_PASSWORD']
email = f'{username}@example.local'

user, created = User.objects.get_or_create(username=username, defaults={'email': email})
user.email = email
user.set_password(password)
user.is_staff = True
user.save()

EmailAddress.objects.filter(user=user).delete()
EmailAddress.objects.create(user=user, email=email, verified=True, primary=True)
print(f'OK: user={user.username} created={created}')
"

# Optional: the IDOR probe's second account + seed Evaluation (mirrors
# naviq_create_idor_seed() in SiftPipe's own blocks/environment.py, which
# only covers a local, non-containerized NaViQ dev server - this is the
# containerized stack's equivalent, same as the test-account block above
# is this entrypoint's own equivalent of naviq_create_test_account()).
# Skipped entirely, not an error, if either var is unset/empty, so a
# deployment that predates this feature keeps working unchanged - same
# "optional env vars" shape the IDOR probe's Mattermost half already uses.
# Must run after the test-account block above: it looks account A up by
# username to own the Evaluation it seeds.
#
# idor_seed.json is written to /app/idor_evidence (a separate volume from
# this container's own /app - see docker-compose.yml's "naviq" service),
# which is bind-mounted to the host's evidence/naviq/ - the exact path
# blocks/targets.py::idor_seed_path("naviq") expects, so SiftPipe's own
# container (which mounts that same host folder at /app/evidence) can
# read it back.
#
# Also degrades gracefully (a log line, not a crash) if the `evaluation`
# app itself isn't importable - real NaViQ has it, but
# test-fixtures/naviq-stub (CI's stand-in for the real, gitignored
# checkout - see its own README.md) does not, and CI's own .env.example
# carries non-empty IDOR_B placeholders (same precedent as the Mattermost
# side's MM_IDOR_B_* vars), so this block for real runs against the stub
# on every CI run. Without this, `set -e` above would turn a plain
# ModuleNotFoundError into a crashed container and a failed healthcheck.
if [ -n "$NAVIQ_IDOR_B_USERNAME" ] && [ -n "$NAVIQ_IDOR_B_PASSWORD" ]; then
    python manage.py shell -c "
import json
import os
from django.contrib.auth import get_user_model
from allauth.account.models import EmailAddress

User = get_user_model()
b_username = os.environ['NAVIQ_IDOR_B_USERNAME']
b_password = os.environ['NAVIQ_IDOR_B_PASSWORD']
b_email = f'{b_username}@example.local'
a_username = os.environ.get('NAVIQ_USERNAME', 'siftpipe_test')
marker_title = 'siftpipe-idor-marker-naviq'

try:
    from evaluation.models import Evaluation, QualityProfile
except ImportError:
    print('SKIP: no evaluation app on this NaViQ checkout (e.g. the CI stub) - IDOR probe setup not applicable here.')
else:
    user_b, _ = User.objects.get_or_create(username=b_username, defaults={'email': b_email})
    user_b.email = b_email
    user_b.set_password(b_password)
    user_b.save()

    EmailAddress.objects.filter(user=user_b).delete()
    EmailAddress.objects.create(user=user_b, email=b_email, verified=True, primary=True)

    user_a = User.objects.get(username=a_username)
    profile = QualityProfile.objects.first()
    if profile is None:
        raise RuntimeError('No QualityProfile exists yet - run the seed_* management commands first')

    evaluation, _ = Evaluation.objects.get_or_create(
        user=user_a, title=marker_title, defaults={'quality_profile': profile}
    )

    os.makedirs('/app/idor_evidence', exist_ok=True)
    with open('/app/idor_evidence/idor_seed.json', 'w') as f:
        json.dump({'evaluation_id': evaluation.id, 'marker_title': marker_title}, f)

    print(f'OK: idor seed ready, evaluation_id={evaluation.id}')
"
else
    echo "NAVIQ_IDOR_B_USERNAME/NAVIQ_IDOR_B_PASSWORD not set - skipping NaViQ IDOR probe setup."
fi

exec python manage.py runserver 0.0.0.0:8001
