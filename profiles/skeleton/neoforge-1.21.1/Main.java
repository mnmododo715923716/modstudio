package @@PACKAGE@@;

import com.mojang.logging.LogUtils;
import net.neoforged.bus.api.IEventBus;
import net.neoforged.fml.ModContainer;
import net.neoforged.fml.common.Mod;
import net.neoforged.fml.event.lifecycle.FMLCommonSetupEvent;
import org.slf4j.Logger;

@Mod(@@CLASS@@.MODID)
public class @@CLASS@@ {
    public static final String MODID = "@@MODID@@";
    private static final Logger LOGGER = LogUtils.getLogger();

    public @@CLASS@@(IEventBus modEventBus, ModContainer modContainer) {
        modEventBus.addListener(this::commonSetup);
    }

    private void commonSetup(final FMLCommonSetupEvent event) {
        LOGGER.info("[{}] common setup complete", MODID);
    }
}
