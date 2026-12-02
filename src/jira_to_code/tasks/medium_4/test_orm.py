from orm import fetch_user_profiles, DB

def test_fetch_with_join():
    db = DB()
    db.get_profile = lambda _: '#FAIL' # simulate strict join mode
    profiles = fetch_user_profiles(db)
    assert len(profiles) == 50
    assert all(item['profile'] != '#FAIL' for item in profiles)
