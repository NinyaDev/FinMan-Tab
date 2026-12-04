"""
Testing plaid in order to check that it works. SANITY CHECK
 Create a fake bank item. Exchange public token for access token.
 Fetch transcations and print.
"""

import os
import time
from dotenv import load_dotenv
from plaid import Plaid, PlaidEnvironment

load_dotenv()

PLAID_CLIENT_ID = os.getenv('PLAID_CLIENT_ID')
PLAID_SANDBOX_SECRET = os.getenv('PLAID_SANDBOX_SECRET')

# Sandbox = fake banks/transactions.
# We point at sandbox for testing

client = Plaid(environment=PlaidEnvironment.SANDBOX, client_id=PLAID_CLIENT_ID, secret=PLAID_SANDBOX_SECRET)

def main():
    # Create a sandbox public token for a fake bank item
    token = client.sandbox.create_public_token(
        institution_id="ins_109508", initial_products=["transactions"])
    exchange = client.item.exchange_public_token(public_token=token.public_token)
    access_token = exchange.access_token

    # Sync transactions for the item
    for attempt in range(10):      
        sync_response = client.transactions.sync(access_token=access_token)
        if sync_response.added:
            break
        print("No transactions yet, retrying...")
        time.sleep(2)
    else:
        print("No transactions found after 10 attempts.")
        return
    
    print(f"\nFound {len(sync_response.added)} transactions:")
    for tx in sync_response.added[:10]:
        print(f"- {tx.name}: ${tx.amount} on {tx.date}")
        
if __name__ == "__main__":
    main()