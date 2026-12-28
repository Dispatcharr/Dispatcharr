"""Advisory web contenders, separate from the authoritative leader lease."""


class LeadershipPreference:
    def __init__(self, ttl):
        self.ttl = ttl

    @staticmethod
    def key(plugin):
        return f"plugin:{plugin}:preferred:v1"

    def advertise(self, client, plugin, owner):
        key = self.key(plugin)
        return bool(client.eval("""
            if redis.call('GET', KEYS[1]) == ARGV[1] then
                return redis.call('EXPIRE', KEYS[1], ARGV[2])
            end
            if redis.call('SET', KEYS[1], ARGV[1], 'NX', 'EX', ARGV[2]) then
                return 1
            end
            return 0
        """, 1, key, owner, self.ttl))

    def withdraw(self, client, plugin, owner):
        return client.eval("""
            if redis.call('GET', KEYS[1]) == ARGV[1] then
                return redis.call('DEL', KEYS[1])
            end
            return 0
        """, 1, self.key(plugin), owner)

    def candidate(self, client, plugin):
        return client.get(self.key(plugin))
