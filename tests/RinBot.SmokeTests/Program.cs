using System.Reflection;
using ArchiSteamFarm.CustomPlugins.Rin;
using ArchiSteamFarm.Plugins.Interfaces;
using ArchiSteamFarm.Steam;

namespace RinBotSmokeTests;

internal static class Program {
	private static int _checks;

	private static void Check(bool condition, string name) {
		_checks++;
		if (!condition) {
			throw new InvalidOperationException($"FAILED: {name}");
		}
		Console.WriteLine($"ok {_checks} - {name}");
	}

	private static int Main() {
		try {
			Run();
			Console.WriteLine($"PASS: {_checks} checks");
			return 0;
		} catch (Exception exception) {
			Console.Error.WriteLine(exception);
			return 1;
		}
	}

	private static void Run() {
		Assembly pluginAssembly = Assembly.Load("ArchiSteamFarm.CustomPlugins.Rin");
		Type[] pluginTypes = pluginAssembly.GetTypes()
			.Where(static type => type is { IsClass: true, IsAbstract: false } && typeof(IPlugin).IsAssignableFrom(type))
			.ToArray();

		Check(pluginTypes.Length == 1, "exactly one IPlugin implementation exists");
		Type rinBotType = pluginTypes[0];
		Check(rinBotType.Name == "RinBot", "plugin implementation is RinBot");

		Type[] requiredInterfaces = {
			typeof(IPlugin),
			typeof(IASF),
			typeof(IBot),
			typeof(IBotCommand),
			typeof(IBotConnection),
			typeof(IBotFriendRequest),
			typeof(IBotMessage),
			typeof(IBotModules),
		};

		foreach (Type interfaceType in requiredInterfaces) {
			Check(interfaceType.IsAssignableFrom(rinBotType), $"RinBot implements {interfaceType.Name}");

			foreach (MethodInfo method in interfaceType.GetMethods()) {
				if (method.IsSpecialName) {
					continue; // Skip property accessors such as IPlugin.Name / IPlugin.Version.
				}
				ParameterInfo[] parameters = method.GetParameters();
				Check(parameters.Length > 0 && parameters[^1].ParameterType == typeof(CancellationToken), $"{interfaceType.Name}.{method.Name} ends with CancellationToken");

				MethodInfo? implementation = rinBotType.GetMethod(
					method.Name,
					BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic,
					binder: null,
					types: parameters.Select(static parameter => parameter.ParameterType).ToArray(),
					modifiers: null
				);
				Check(implementation != null, $"RinBot implements {method.Name} with ASF 7 signature");
			}
		}

		object instance = Activator.CreateInstance(rinBotType, nonPublic: true) ?? throw new InvalidOperationException("Unable to create RinBot instance");
		IPlugin plugin = (IPlugin) instance;
		Check(plugin.Name == "RinBot", "plugin Name is RinBot");
		Check(plugin.Version.Major >= 1, "plugin Version is populated");
		Check(
			rinBotType.GetCustomAttributes(inherit: false).Any(static attribute => attribute.GetType().FullName == "System.Composition.ExportAttribute"),
			"RinBot carries [Export(typeof(IPlugin))]"
		);

		// Cancellation must win before rate limiting or touching the bot/network.
		CancellationToken cancelled = new(canceled: true);
		Task<string?> command = ((IBotCommand) instance).OnBotCommand(null!, EBotUserAccess.None, "/CAT", new[] { "CAT" }, 0, cancelled);
		Check(command.IsCanceled, "pre-cancelled command stops before image lookup");

		// Default configuration must be conservative and load cleanly from the build output directory.
		Check(!RinConfig.Instance.SetuAllowR18, "default SetuAllowR18 is false");
		Check(!RinConfig.Instance.SetuEnableMixedMode, "default SetuEnableMixedMode is false");
		Check(RinConfig.Instance.SetuMaxCount > 0, "default SetuMaxCount is positive");
		Check(RinConfig.Instance.SetuMaxRequestsPerMinute > 0, "default rate limit is positive");
		Check(!Utils.IsR18Allowed(), "IsR18Allowed is false by default");
		Check(Utils.IsTimeAllowed(), "IsTimeAllowed is true when time restriction is disabled");
		Check(!Utils.ShouldIncludeR18InMixedMode(), "ShouldIncludeR18InMixedMode is false by default");

		Check(Utils.HasSufficientPermission(EBotUserAccess.Operator), "Operator has R18 permission");
		Check(Utils.HasSufficientPermission(EBotUserAccess.Master), "Master has R18 permission");
		Check(Utils.HasSufficientPermission(EBotUserAccess.Owner), "Owner has R18 permission");
		Check(!Utils.HasSufficientPermission(EBotUserAccess.FamilySharing), "FamilySharing lacks R18 permission by default");
		Check(!Utils.HasSufficientPermission(EBotUserAccess.None), "None lacks R18 permission");

		Dictionary<ulong, (int count, DateTime lastRequestTime)> limits = new();
		const ulong steamID = 76561198000000000UL;
		const ulong otherSteamID = 76561198000000001UL;
		int maxRequests = RinConfig.Instance.SetuMaxRequestsPerMinute;
		Check(!Utils.IsRateLimitExceeded(limits, steamID), "new user is not rate limited");
		for (int i = 0; i < maxRequests - 1; i++) {
			Utils.UpdateUserRequestCount(limits, steamID);
		}
		Check(!Utils.IsRateLimitExceeded(limits, steamID), "user below limit is not rate limited");
		Utils.UpdateUserRequestCount(limits, steamID);
		Check(Utils.IsRateLimitExceeded(limits, steamID), "user at limit is rate limited");
		Check(!Utils.IsRateLimitExceeded(limits, otherSteamID), "rate limit is per Steam ID");
	}
}