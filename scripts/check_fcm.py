"""
Does PUSH_PROVIDER=fcm work? (Phase 4, from DevJourney and ConnectHub.)

    python -m scripts.check_fcm                 a DRY RUN: FCM checks the key and the
                                                project, and sends nothing
    python -m scripts.check_fcm --token <fcm>   a REAL push to one device (copy the
                                                token from the app's debug log)

The dry run sends to a made-up token: when the credentials work, FCM answers
"not a valid registration token", which is the success answer here (it only
looks at the token after accepting the key and the project).
"""

import argparse
import asyncio

from app.core.config import settings
from app.core.push import PushMessage, check_credentials, get_sender


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--token", help="send a real test push to this FCM registration token")
    args = parser.parse_args()

    print(f"PUSH_PROVIDER={settings.push_provider}")
    if args.token is None:
        print(await check_credentials())
        return
    message = PushMessage(
        token=args.token,
        title="RoamReady test",
        body="If you can read this, trip updates can reach this phone.",
        data={"type": "TEST"},
        collapse_key="test",
    )
    [result] = await get_sender().send([message])
    if result.ok:
        print("SENT: FCM accepted it. Check the phone.")
    else:
        print(f"NOT SENT: {result.error} (dead token: {result.dead_token}, retry later: {result.retry})")


if __name__ == "__main__":
    asyncio.run(main())
