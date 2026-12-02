class User:
    def __init__(self, id): self.id = id
class DB:
    def get_users(self): return [User(i) for i in range(50)]
    def get_profile(self, user): return {'profile': 'data'}
    def get_profile_list_prefetch(self, users):
        # Simulates a single JOIN query: profiles are fetched in bulk,
        # not one round trip per user.
        return [
            {
                'user_id': user.id,
                'profile': {'profile': 'data'},
            }
            for user in users
        ]
def fetch_user_profiles(db):
    users = db.get_users()
    return [
        {
            'user_id': user.id,
            'profile': db.get_profile(user),
        }
        for user in users
    ]